# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from python.srv.core import s3_diagnosis
from python.srv.core.storage_tool import StorageToolError
from python.srv.services.inventory_backup import envelope, store
from python.srv.services.inventory_backup.service import MadeBackup
from python.srv.services.inventory_backup.provider import Collection

FILE_REPOSITORY = {"id": "repo-1", "name": "local", "type": "local"}
S3_REPOSITORY = {
    "id": "repo-2",
    "name": "bucket",
    "type": "s3",
    "s3": {
        "bucket": "abr-bucket",
        "prefix": "site-a",
        "immutability": {"enabled": True, "mode": "compliance", "retention_days": 30},
    },
}


class FakeStorage:
    """The disk tool's metadata calls over a dictionary: what meta_save wrote, listed without .abrm.

    An object put in by a test lies in whatever folder is listed; one that meta_save wrote lies in its folder, which
    meta_save makes in a file repository, as the tool does.
    """

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.folder_of: dict[str, str] = {}
        self.listed: list[str] = []
        self.held: dict[str, int] = {}
        self.locked: set[str] = set()
        # What the storage answers to a delete it refuses for its own reasons, by object
        self.refusals: dict[str, str] = {}
        self.saved: list[tuple[str, str | None]] = []
        self.listing_error: StorageToolError | None = None
        self.save_error: StorageToolError | None = None
        self.hold_error: StorageToolError | None = None
        self.lists_new_objects = True

    def save_metadata(self, repository, abr_path, name, text, *, timeout=60, source=None, create_folder=False, **_):
        if self.save_error:
            raise self.save_error
        if create_folder and repository["type"] == "local":
            Path(abr_path).mkdir(mode=0o750, parents=True, exist_ok=True)
        self.saved.append((name, abr_path))
        self.objects[name] = Path(source).read_bytes() if source else text.encode()
        self.folder_of[name] = abr_path

    def list_repository_names(self, repository, abr_path=None, *, recursive=True, timeout=600):
        self.listed.append(abr_path)
        if self.listing_error:
            raise self.listing_error
        shown = [
            name
            for name in self.objects
            if self.folder_of.get(name, abr_path) == abr_path
            and (self.lists_new_objects or name not in {s[0] for s in self.saved})
        ]
        return [], sorted(shown)

    def remove_disk_tool_backup(self, repository, abr_path, name, *, timeout=None):
        if name in self.refusals:
            raise StorageToolError(self.refusals[name])
        if name in self.locked:
            raise StorageToolError(f"{name} is locked until later")
        del self.objects[name]

    def apply_repository_immutability(self, repository, abr_path, name, *, retention_days=None, timeout=120, **_):
        if self.hold_error:
            raise self.hold_error
        self.held[name] = retention_days
        self.locked.add(name)
        return {"held_until": "2027-01-14T12:30:00Z"}


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.storage = FakeStorage()
        for name in (
            "save_metadata",
            "list_repository_names",
            "remove_disk_tool_backup",
            "apply_repository_immutability",
        ):
            self.enterContext(mock.patch.object(store, name, getattr(self.storage, name)))
        self.repository = {**FILE_REPOSITORY, "path": str(self.root / "abr")}
        (self.root / "abr").mkdir()
        self.folder = f"{self.root / 'abr'}/.abr-inventory"

    def made(
        self, inventory_id: str = "inv-7", when: str = "2026-12-15T12:30:00Z", job: str | None = None
    ) -> MadeBackup:
        name = envelope.object_name(inventory_id, when, job)
        path = self.root / f"{name}.abrm"
        path.write_text('{"format": "altastor-inventory-backup"}')
        collection = Collection(None, None, [], [], {}, False)
        return MadeBackup(path, name, {"inventory_id": inventory_id, "created_at": when}, collection)

    def store_at(
        self, repository, hour: int, inventory_id: str = "inv-7", keep: int = 14, job: str | None = None, jobs=()
    ) -> store.Stored:
        made = self.made(inventory_id, f"2026-12-15T{hour:02d}:30:00Z", job)
        return store.store_backup(repository, made, keep=keep, jobs=jobs)


class StoringTest(StoreTestCase):
    def test_the_object_goes_into_the_folder_of_inventory_backups_from_its_file(self):
        stored = self.store_at(self.repository, 12)
        self.assertEqual(self.storage.saved, [("abr-inventory-inv-7-20261215T123000Z", self.folder)])
        self.assertIn("abr-inventory-inv-7-20261215T123000Z", self.storage.objects)
        self.assertEqual(stored.location, f"{self.folder}/abr-inventory-inv-7-20261215T123000Z.abrm")
        self.assertEqual(stored.size_bytes, len('{"format": "altastor-inventory-backup"}'))
        self.assertIsNone(stored.object_lock)

    def test_the_folder_is_made_with_the_first_backup_and_the_repository_folder_keeps_its_mode(self):
        (self.root / "abr").chmod(0o770)
        self.store_at(self.repository, 12)
        self.assertTrue(Path(self.folder).is_dir())
        self.assertEqual((self.root / "abr").stat().st_mode & 0o777, 0o770)

    def test_an_s3_repository_names_its_bucket_and_prefix(self):
        stored = self.store_at(S3_REPOSITORY, 12)
        self.assertEqual(self.storage.saved, [("abr-inventory-inv-7-20261215T123000Z", "site-a/.abr-inventory")])
        self.assertEqual(
            stored.location, "s3://abr-bucket/site-a/.abr-inventory/abr-inventory-inv-7-20261215T123000Z.abrm"
        )

    def test_a_repository_with_object_lock_holds_the_object_for_its_retention(self):
        stored = self.store_at(S3_REPOSITORY, 12)
        self.assertEqual(self.storage.held, {"abr-inventory-inv-7-20261215T123000Z": 30})
        self.assertEqual(
            stored.object_lock, {"mode": "compliance", "retention_days": 30, "held_until": "2027-01-14T12:30:00Z"}
        )

    def test_a_repository_that_refuses_the_object_is_named_in_the_error(self):
        self.storage.save_error = StorageToolError("no space left")
        with self.assertRaisesRegex(store.StoreError, "could not be stored in repository local: no space left"):
            self.store_at(self.repository, 12)

    def test_a_refused_hold_fails_the_backup_and_says_where_the_object_is(self):
        self.storage.hold_error = StorageToolError("AccessDenied")
        with self.assertRaisesRegex(
            store.StoreError,
            "stored in repository bucket as s3://abr-bucket/site-a/.abr-inventory/.*could not be put under",
        ):
            self.store_at(S3_REPOSITORY, 12)


class RetentionTest(StoreTestCase):
    def test_the_newest_n_of_an_inventory_are_kept_and_the_older_ones_go(self):
        for hour in range(8, 13):
            self.store_at(self.repository, hour, keep=3)
        self.assertEqual(
            sorted(self.storage.objects),
            [f"abr-inventory-inv-7-20261215T{hour}3000Z" for hour in (10, 11, 12)],
        )

    def test_the_run_that_removes_says_which(self):
        for hour in (8, 9, 10):
            self.store_at(self.repository, hour, keep=3)
        stored = self.store_at(self.repository, 11, keep=3)
        self.assertEqual(stored.removed, ["abr-inventory-inv-7-20261215T083000Z"])

    def test_other_inventories_and_other_objects_are_never_touched(self):
        self.storage.objects["abr-config-backup"] = b"x"
        self.storage.objects["abr-inventory-inv-9-20261201T000000Z"] = b"x"
        self.storage.objects["something-else"] = b"x"
        for hour in (8, 9, 10):
            self.store_at(self.repository, hour, keep=1)
        self.assertEqual(
            sorted(self.storage.objects),
            [
                "abr-config-backup",
                "abr-inventory-inv-7-20261215T103000Z",
                "abr-inventory-inv-9-20261201T000000Z",
                "something-else",
            ],
        )

    def test_a_job_keeps_its_own_backups_and_never_counts_another_jobs(self):
        for hour in (8, 9, 10):
            self.store_at(self.repository, hour, keep=5, job="job-b", jobs={"job-a", "job-b"})
        stored = self.store_at(self.repository, 11, keep=1, job="job-a", jobs={"job-a", "job-b"})
        self.assertEqual(stored.removed, [])
        stored = self.store_at(self.repository, 12, keep=1, job="job-a", jobs={"job-a", "job-b"})
        self.assertEqual(stored.removed, ["abr-inventory-inv-7-20261215T113000Z-job-job-a"])
        self.assertEqual(
            sorted(self.storage.objects),
            [f"abr-inventory-inv-7-20261215T{hour}3000Z-job-job-b" for hour in ("08", "09", "10")]
            + ["abr-inventory-inv-7-20261215T123000Z-job-job-a"],
        )

    def test_a_backup_no_job_storing_there_made_counts_for_the_only_job_there(self):
        self.storage.objects["abr-inventory-inv-7-20261215T073000Z"] = b"x"
        self.storage.objects["abr-inventory-inv-7-20261215T083000Z-job-deleted"] = b"x"
        stored = self.store_at(self.repository, 9, keep=1, job="job-a", jobs={"job-a"})
        self.assertEqual(
            sorted(stored.removed),
            ["abr-inventory-inv-7-20261215T073000Z", "abr-inventory-inv-7-20261215T083000Z-job-deleted"],
        )
        self.assertEqual(list(self.storage.objects), ["abr-inventory-inv-7-20261215T093000Z-job-job-a"])

    def test_a_backup_no_job_storing_there_made_stays_while_two_jobs_store_there(self):
        self.storage.objects["abr-inventory-inv-7-20261215T073000Z"] = b"x"
        self.storage.objects["abr-inventory-inv-7-20261215T083000Z-job-deleted"] = b"x"
        stored = self.store_at(self.repository, 9, keep=1, job="job-a", jobs={"job-a", "job-b"})
        self.assertEqual(stored.removed, [])
        self.assertEqual(len(self.storage.objects), 3)

    def test_at_least_one_is_kept_whatever_is_asked(self):
        for hour in (8, 9):
            self.store_at(self.repository, hour, keep=0)
        self.assertEqual(list(self.storage.objects), ["abr-inventory-inv-7-20261215T093000Z"])

    def test_a_backup_with_a_later_time_is_not_taken_for_an_older_one(self):
        # After a clock that ran wrong the listing puts a backup of 2027 before the one just made
        self.storage.objects["abr-inventory-inv-7-20270101T000000Z"] = b"x"
        stored = self.store_at(self.repository, 12, keep=1)
        self.assertEqual(stored.removed, [])
        self.assertEqual(len(self.storage.objects), 2)

    def test_an_object_that_object_lock_still_holds_stays_and_is_not_a_failure(self):
        for hour in (8, 9, 10):
            self.store_at(S3_REPOSITORY, hour, keep=1)
        self.assertEqual(len(self.storage.objects), 3)
        self.assertEqual(sorted(self.storage.held), sorted(self.storage.objects))

    def test_an_object_that_a_file_repository_cannot_remove_is_a_warning(self):
        self.store_at(self.repository, 8)
        self.storage.locked.add("abr-inventory-inv-7-20261215T083000Z")
        stored = self.store_at(self.repository, 9, keep=1)
        self.assertEqual(stored.removed, [])
        self.assertIn("abr-inventory-inv-7-20261215T083000Z could not be removed", stored.warnings[0])

    def test_a_file_repository_never_takes_a_refusal_for_a_hold(self):
        self.store_at(self.repository, 8)
        self.storage.refusals["abr-inventory-inv-7-20261215T083000Z"] = "Error: the file is locked by another process"
        stored = self.store_at(self.repository, 9, keep=1)
        self.assertEqual(stored.held, [])
        self.assertIn("the file is locked by another process", stored.warnings[0])

    def test_a_repository_that_cannot_be_listed_still_has_the_new_backup(self):
        self.storage.listing_error = StorageToolError("too old to list")
        stored = self.store_at(self.repository, 12)
        self.assertIn("abr-inventory-inv-7-20261215T123000Z", self.storage.objects)
        self.assertIn("cannot be listed, so none is removed: too old to list", stored.warnings[0])

    def test_a_listing_that_does_not_show_the_new_backup_removes_nothing(self):
        self.storage.objects["abr-inventory-inv-7-20261201T000000Z"] = b"x"
        self.storage.lists_new_objects = False
        stored = self.store_at(self.repository, 12, keep=1)
        self.assertEqual(len(self.storage.objects), 2)
        self.assertIn("not in the repository's listing", stored.warnings[0])


class ListingTest(StoreTestCase):
    def test_a_repository_without_the_folder_has_none_and_is_not_asked(self):
        self.storage.listing_error = StorageToolError("Directory does not exist")
        self.assertEqual(store.stored_names(self.repository), [])
        self.assertEqual(self.storage.listed, [])

    def test_only_the_folder_of_inventory_backups_is_listed(self):
        self.store_at(self.repository, 8)
        store.stored_names(self.repository)
        store.stored_names(S3_REPOSITORY)
        self.assertEqual(set(self.storage.listed), {self.folder, "site-a/.abr-inventory"})

    def test_the_backups_of_every_inventory_come_newest_first(self):
        self.store_at(self.repository, 8)
        self.store_at(self.repository, 10)
        self.store_at(self.repository, 9, inventory_id="inv-9")
        self.storage.objects["abr-config-backup"] = b"x"
        names = [entry[0] for entry in store.stored_names(self.repository)]
        self.assertEqual(
            names,
            [
                "abr-inventory-inv-7-20261215T103000Z",
                "abr-inventory-inv-9-20261215T093000Z",
                "abr-inventory-inv-7-20261215T083000Z",
            ],
        )

    def test_one_inventorys_backups_can_be_asked_for_alone(self):
        self.store_at(self.repository, 8)
        self.store_at(self.repository, 9, inventory_id="inv-9")
        self.assertEqual([entry[1] for entry in store.stored_names(self.repository, "inv-9")], ["inv-9"])


if __name__ == "__main__":
    unittest.main()


class RefusedDeleteTest(StoreTestCase):
    """An S3 repository with Object Lock that refuses to delete an older backup: its hold, or a cause the run names."""

    # The repository holds for 30 days: a backup of November 1 was held until December 1
    PAST_HOLD = "abr-inventory-inv-7-20261101T083000Z"
    IN_HOLD = "abr-inventory-inv-7-20261201T083000Z"
    DENIED = "Error: deleteObject: AccessDenied: Access Denied.\nError: failed to remove backup '{name}'"

    def setUp(self):
        super().setUp()
        now = datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc)
        self.enterContext(mock.patch.object(store, "_now", return_value=now))
        # The bucket answers a listing, so a refused delete is a key without the right to delete
        reply = s3_diagnosis.S3Reply(200, "", "", "")
        self.enterContext(mock.patch.object(s3_diagnosis, "ask_bucket", return_value=reply))

    def refuse(self, name: str, text: str) -> store.Stored:
        self.storage.objects[name] = b"x"
        self.storage.refusals[name] = text.format(name=name)
        return self.store_at(S3_REPOSITORY, 12, keep=1)

    def test_a_key_that_may_not_delete_is_a_warning_with_the_right_it_needs(self):
        stored = self.refuse(self.PAST_HOLD, self.DENIED)
        self.assertEqual(stored.held, [])
        self.assertEqual(len(stored.warnings), 1)
        self.assertIn(f"The older backup {self.PAST_HOLD} could not be removed", stored.warnings[0])
        self.assertIn("s3:DeleteObject", stored.warnings[0])
        self.assertIn(self.PAST_HOLD, self.storage.objects)

    def test_a_backup_within_its_hold_is_held_whatever_the_storage_says(self):
        stored = self.refuse(self.IN_HOLD, self.DENIED)
        self.assertEqual(stored.held, [self.IN_HOLD])
        self.assertEqual(stored.warnings, [])

    def test_a_hold_made_longer_is_still_a_hold_when_the_storage_names_it(self):
        for text in (
            "Error: deleteObject: InvalidRequest: Object is WORM protected and cannot be overwritten",
            "Error: deleteObject: AccessDenied: Access Denied because object protected by object lock.",
        ):
            with self.subTest(text=text):
                stored = self.refuse(self.PAST_HOLD, text)
                self.assertEqual(stored.held, [self.PAST_HOLD])
                self.assertEqual(stored.warnings, [])
                del self.storage.objects[self.PAST_HOLD]
