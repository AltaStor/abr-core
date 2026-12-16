# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The copy of a cluster's database, recovered from the files the node helper read.

pmxcfs holds no lock on /var/lib/pve-cluster/config.db, so no SQLite client may open the live file: a client breaks the
node's write-ahead log.
The helper reads config.db and config.db-wal as plain files.
Here they go into a private folder, where SQLite recovers them as it does after a crash, makes the log part of the
database and checks it, and one self-contained file comes out.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from ...services.inventory_backup.archive import Item

DATABASE = "config.db"
TREE_PREFIX = "cluster/pve/"
# How the tree table marks a regular file; pmxcfs uses the values of readdir's d_type
FILE_TYPE = 8
VERSION_ROW = 0
# How many differences are listed by name
LISTED = 5
# A file every node rewrites by itself every ten seconds, with or without HA, so the two reads never agree on it.
# A rewrite goes through a temporary file, which only one of the two reads may see.
VOLATILE = re.compile(r"nodes/[^/]+/lrm_status(\.tmp\.[0-9]+)?")


class DatabaseCopyError(Exception):
    """The files do not make a database that SQLite opens and finds whole."""


@dataclass(frozen=True)
class RecoveredDatabase:
    path: Path
    files: int
    # The version of the database's write counter, the row pmxcfs keeps as __version__
    version: int | None
    from_log: bool


def recover_database(database: Path, log: Path | None, folder: Path) -> RecoveredDatabase:
    """Recover config.db and its log from two copies, into the single file folder/config.db.

    The inputs stay as they are.
    Raises DatabaseCopyError when SQLite cannot open the result or its integrity check finds a fault.
    """
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    work = folder / DATABASE
    for leftover in (work, Path(f"{work}-wal"), Path(f"{work}-shm"), Path(f"{work}-journal")):
        leftover.unlink(missing_ok=True)
    shutil.copyfile(database, work)
    os.chmod(work, 0o600)
    from_log = bool(log is not None and log.stat().st_size > 0)
    if from_log:
        shutil.copyfile(log, f"{work}-wal")
        os.chmod(f"{work}-wal", 0o600)
    try:
        connection = sqlite3.connect(work)
        try:
            # Applies every valid frame of the log; a frame cut short at the end is where the log ends
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            verdict = [row[0] for row in connection.execute("PRAGMA integrity_check").fetchall()]
            if verdict != ["ok"]:
                raise DatabaseCopyError("The database copy fails its integrity check: " + "; ".join(verdict[:3]))
            connection.execute("PRAGMA journal_mode=DELETE").fetchall()
            files = connection.execute(
                "SELECT COUNT(*) FROM tree WHERE type = ? AND inode != ?", (FILE_TYPE, VERSION_ROW)
            ).fetchone()[0]
            row = connection.execute("SELECT version FROM tree WHERE inode = ?", (VERSION_ROW,)).fetchone()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise DatabaseCopyError(f"The database copy cannot be opened: {exc}") from exc
    for leftover in (Path(f"{work}-wal"), Path(f"{work}-shm")):
        leftover.unlink(missing_ok=True)
    return RecoveredDatabase(work, int(files), int(row[0]) if row else None, from_log)


def _paths(connection: sqlite3.Connection) -> dict[int, tuple[int, str, int]]:
    return {
        inode: (parent, name, kind)
        for inode, parent, name, kind in connection.execute("SELECT inode, parent, name, type FROM tree")
    }


def tree_files(database: Path) -> Iterable[tuple[str, int, str]]:
    """The regular files of the database's tree as (path, size, SHA-256), the paths as /etc/pve shows them.

    The database is opened read-only.
    """
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        entries = _paths(connection)
        for inode, (parent, name, kind) in sorted(entries.items()):
            if kind != FILE_TYPE or inode == VERSION_ROW:
                continue
            parts, current, guard = [name], parent, 0
            while current != 0 and guard < 64:
                step = entries.get(current)
                if step is None:
                    break
                parts.append(step[1])
                current, guard = step[0], guard + 1
            data = connection.execute("SELECT data FROM tree WHERE inode = ?", (inode,)).fetchone()[0]
            content = data.encode("utf-8") if isinstance(data, str) else bytes(data or b"")
            yield "/".join(reversed(parts)), len(content), hashlib.sha256(content).hexdigest()
    finally:
        connection.close()


def compare_with_tree(database: Path, items: Iterable[Item]) -> list[str]:
    """What differs between the database's files and the tree the helper read from /etc/pve, as short sentences.

    A few differences are normal on a cluster that is being written to: a file changes between the two reads.
    The files that change all the time by themselves are left out.
    """
    tree = {
        item.path[len(TREE_PREFIX) :]: item
        for item in items
        if item.path.startswith(TREE_PREFIX) and item.type == "file"
    }
    tree = {path: item for path, item in tree.items() if not VOLATILE.fullmatch(path)}
    in_database = {path: (size, digest) for path, size, digest in tree_files(database) if not VOLATILE.fullmatch(path)}
    problems = []
    for path in sorted(in_database.keys() - tree.keys()):
        problems.append(f"{path} is in the database and not in the file tree")
    for path in sorted(tree.keys() - in_database.keys()):
        problems.append(f"{path} is in the file tree and not in the database")
    for path in sorted(tree.keys() & in_database.keys()):
        if (tree[path].size, tree[path].sha256) != in_database[path]:
            problems.append(f"{path} differs between the database and the file tree")
    return problems


def summary(problems: list[str], files: int) -> str | None:
    """One warning for the differences, or None when there are none."""
    if not problems:
        return None
    listed = ", ".join(problem.split(" ", 1)[0] for problem in problems[:LISTED])
    more = f" and {len(problems) - LISTED} more" if len(problems) > LISTED else ""
    return (
        f"{len(problems)} of the {files} files differ between the database copy and the file tree ({listed}{more}); "
        "the cluster changed while it was read"
    )
