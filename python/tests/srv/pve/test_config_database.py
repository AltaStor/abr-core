# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from python.srv.plugins.pve import config_database
from python.srv.plugins.pve.config_database import DatabaseCopyError, recover_database
from python.srv.services.inventory_backup.archive import Item

DIRECTORY, FILE = 4, 8


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class DatabaseTestCase(unittest.TestCase):
    """A database in the shape pmxcfs keeps, with a log that has not been checkpointed, as on a node."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.live = self.root / "live"
        self.live.mkdir()
        self.connection = sqlite3.connect(self.live / "config.db")
        self.addCleanup(self.connection.close)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA wal_autocheckpoint=0")
        self.connection.execute(
            "CREATE TABLE tree (inode INTEGER PRIMARY KEY NOT NULL, parent INTEGER NOT NULL, version INTEGER NOT NULL,"
            " writer INTEGER NOT NULL, mtime INTEGER NOT NULL, type INTEGER NOT NULL, name TEXT NOT NULL, data BLOB)"
        )
        self.next_inode = 2
        self.add(0, "__version__", FILE, None, inode=0)
        self.directories = {"": 0}

    def add(self, parent: int, name: str, kind: int, data: bytes | None, inode: int | None = None) -> int:
        if inode is None:
            inode, self.next_inode = self.next_inode, self.next_inode + 1
        self.connection.execute(
            "INSERT INTO tree VALUES (?, ?, ?, 0, 1700000000, ?, ?, ?)", (inode, parent, inode, kind, name, data)
        )
        self.connection.commit()
        return inode

    def folder_named(self, path: str) -> int:
        parent = 0
        walked = ""
        for part in path.split("/"):
            walked = f"{walked}/{part}".lstrip("/")
            if walked not in self.directories:
                self.directories[walked] = self.add(parent, part, DIRECTORY, None)
            parent = self.directories[walked]
        return parent

    def file(self, path: str, data: bytes) -> None:
        folder, _, name = path.rpartition("/")
        self.add(self.folder_named(folder) if folder else 0, name, FILE, data)

    def copy_live(self) -> tuple[Path, Path | None]:
        """What the helper reads: the two files as they are while the database is open."""
        copied = self.root / "copied"
        copied.mkdir(exist_ok=True)
        shutil.copyfile(self.live / "config.db", copied / "config.db")
        wal = self.live / "config.db-wal"
        if wal.exists():
            shutil.copyfile(wal, copied / "config.db-wal")
            return copied / "config.db", copied / "config.db-wal"
        return copied / "config.db", None


class RecoveryTest(DatabaseTestCase):
    def test_what_only_the_log_holds_is_in_the_copy(self):
        self.file("storage.cfg", b"dir: local\n")
        self.file("nodes/pve1/qemu-server/100.conf", b"cores: 2\n")
        database, log = self.copy_live()
        self.assertGreater(log.stat().st_size, 0)
        # The database file alone knows nothing of those rows: the writes are all in the log
        lone = self.root / "lone.db"
        shutil.copyfile(database, lone)
        with closing(sqlite3.connect(lone)) as alone:
            with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
                alone.execute("SELECT COUNT(*) FROM tree")
        recovered = recover_database(database, log, self.root / "work")
        self.assertEqual(recovered.files, 2)
        self.assertTrue(recovered.from_log)
        with closing(sqlite3.connect(recovered.path)) as check:
            self.assertEqual(check.execute("SELECT COUNT(*) FROM tree").fetchone()[0], 6)

    def test_the_result_is_one_private_file_without_a_log(self):
        self.file("a", b"1")
        database, log = self.copy_live()
        recovered = recover_database(database, log, self.root / "work")
        names = sorted(path.name for path in recovered.path.parent.iterdir())
        self.assertEqual(names, ["config.db"])
        self.assertEqual(stat.S_IMODE(recovered.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(recovered.path.parent.stat().st_mode), 0o700)
        with closing(sqlite3.connect(recovered.path)) as check:
            self.assertEqual(check.execute("PRAGMA journal_mode").fetchone()[0], "delete")

    def test_the_files_that_were_read_are_left_as_they_were(self):
        self.file("a", b"1")
        database, log = self.copy_live()
        before = (sha(database.read_bytes()), sha(log.read_bytes()))
        recover_database(database, log, self.root / "work")
        self.assertEqual((sha(database.read_bytes()), sha(log.read_bytes())), before)

    def test_a_database_without_a_log_is_recovered_too(self):
        self.file("a", b"1")
        self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        self.connection.close()
        database, log = self.copy_live()
        recovered = recover_database(database, log, self.root / "work")
        self.assertEqual((recovered.files, recovered.from_log), (1, False))

    def test_the_write_counter_row_is_reported(self):
        self.file("a", b"1")
        database, log = self.copy_live()
        self.assertEqual(recover_database(database, log, self.root / "work").version, 0)

    def test_a_log_cut_in_the_middle_gives_a_whole_database_up_to_where_it_ends(self):
        for number in range(40):
            self.file(f"d/file-{number}", b"x" * 3000)
        database, log = self.copy_live()
        log.write_bytes(log.read_bytes()[: log.stat().st_size * 2 // 3 + 17])
        recovered = recover_database(database, log, self.root / "work")
        self.assertGreater(recovered.files, 0)
        self.assertLess(recovered.files, 40)

    def test_a_file_that_is_not_a_database_is_refused(self):
        garbage = self.root / "garbage.db"
        garbage.write_bytes(b"this is not a database" * 100)
        with self.assertRaises(DatabaseCopyError):
            recover_database(garbage, None, self.root / "work")

    def test_a_damaged_page_is_found_by_the_integrity_check(self):
        self.file("a", b"1" * 20000)
        self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        self.connection.close()
        database, _ = self.copy_live()
        data = bytearray(database.read_bytes())
        # The header of the table's first page: its type byte and the count of its cells
        data[4096 : 4096 + 8] = b"\xff" * 8
        database.write_bytes(bytes(data))
        with self.assertRaises(DatabaseCopyError):
            recover_database(database, None, self.root / "work")

    def test_an_earlier_copy_in_the_folder_does_not_leak_into_the_next(self):
        self.file("a", b"1")
        database, log = self.copy_live()
        work = self.root / "work"
        recover_database(database, log, work)
        (work / "config.db-wal").write_bytes(b"stale")
        self.file("b", b"2")
        database, log = self.copy_live()
        self.assertEqual(recover_database(database, log, work).files, 2)


class TreeComparisonTest(DatabaseTestCase):
    def recovered(self) -> Path:
        database, log = self.copy_live()
        return recover_database(database, log, self.root / "work").path

    @staticmethod
    def item(path: str, data: bytes) -> Item:
        return Item(f"cluster/pve/{path}", "file", size=len(data), sha256=sha(data))

    def test_paths_are_built_from_the_parents(self):
        self.file("storage.cfg", b"dir: local\n")
        self.file("nodes/pve1/qemu-server/100.conf", b"cores: 2\n")
        self.file("priv/shadow.cfg", b"root@pam:x\n")
        found = {path: size for path, size, _ in config_database.tree_files(self.recovered())}
        self.assertEqual(found, {"storage.cfg": 11, "nodes/pve1/qemu-server/100.conf": 9, "priv/shadow.cfg": 11})

    def test_a_tree_that_matches_gives_no_difference(self):
        self.file("storage.cfg", b"dir: local\n")
        self.file("nodes/pve1/lxc/101.conf", b"arch: amd64\n")
        items = [self.item("storage.cfg", b"dir: local\n"), self.item("nodes/pve1/lxc/101.conf", b"arch: amd64\n")]
        self.assertEqual(config_database.compare_with_tree(self.recovered(), items), [])

    def test_a_changed_a_missing_and_an_extra_file_are_named(self):
        self.file("storage.cfg", b"dir: local\n")
        self.file("user.cfg", b"user:root@pam\n")
        items = [self.item("storage.cfg", b"dir: other\n"), self.item("datacenter.cfg", b"keyboard: en-us\n")]
        problems = config_database.compare_with_tree(self.recovered(), items)
        self.assertEqual(
            problems,
            [
                "user.cfg is in the database and not in the file tree",
                "datacenter.cfg is in the file tree and not in the database",
                "storage.cfg differs between the database and the file tree",
            ],
        )

    def test_items_outside_the_cluster_tree_are_not_compared(self):
        self.file("a", b"1")
        items = [self.item("a", b"1"), Item("cluster/corosync/authkey", "file", size=1, sha256=sha(b"k"))]
        self.assertEqual(config_database.compare_with_tree(self.recovered(), items), [])

    def test_the_status_every_node_rewrites_by_itself_is_not_compared(self):
        self.file("storage.cfg", b"dir: local\n")
        self.file("nodes/pve1/lrm_status", b'{"timestamp":1}')
        self.file("nodes/pve2/lrm_status", b'{"timestamp":2}')
        items = [
            self.item("storage.cfg", b"dir: local\n"),
            self.item("nodes/pve1/lrm_status", b'{"timestamp":9}'),
        ]
        self.assertEqual(config_database.compare_with_tree(self.recovered(), items), [])

    def test_the_temporary_file_of_a_status_rewrite_is_not_compared(self):
        self.file("nodes/pve1/lrm_status.tmp.1063", b'{"timestamp":1}')
        items = [self.item("nodes/pve2/lrm_status.tmp.1475", b'{"timestamp":2}')]
        self.assertEqual(config_database.compare_with_tree(self.recovered(), items), [])

    def test_a_file_that_only_looks_like_the_status_is_compared(self):
        self.file("nodes/pve1/qemu-server/lrm_status", b"a")
        items = [self.item("nodes/pve1/qemu-server/lrm_status", b"b")]
        self.assertEqual(
            config_database.compare_with_tree(self.recovered(), items),
            ["nodes/pve1/qemu-server/lrm_status differs between the database and the file tree"],
        )

    def test_the_summary_names_a_few_files_and_counts_the_rest(self):
        problems = [f"f{n} differs between the database and the file tree" for n in range(8)]
        text = config_database.summary(problems, 100)
        self.assertIn("8 of the 100 files differ", text)
        self.assertIn("f0, f1, f2, f3, f4 and 3 more", text)
        self.assertIsNone(config_database.summary([], 100))


if __name__ == "__main__":
    unittest.main()
