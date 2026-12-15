# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Reading the stream of the node helper's collect-config, which abr-pve-backup's formats/collect-config.md fixes.

A node answers with a tar that ends with its manifest.
The node is not trusted: the stream is checked as a whole before any of it goes into a backup.
Every member must be a regular file or a link, named inside the part it belongs to, and must match the manifest's size
and SHA-256, and the manifest must list every member and nothing else.
"""

from __future__ import annotations

import hashlib
import json
import re
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from ...services.inventory_backup.archive import ArchiveError, Item, check_member_path, compare_items

FORMAT = "abr-pve-collection"
VERSION = 1
MANIFEST = "manifest.json"
PARTS = ("cluster", "node")
NODE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
COPY_BYTES = 1 << 20
MAX_MANIFEST_BYTES = 64 << 20
MAX_TEXT = 300
# What each part may hold, as path prefixes; a node names its own members only
CLUSTER_PREFIXES = ("cluster/raw/", "cluster/pve/", "cluster/corosync/")
RAW_DATABASE = "cluster/raw/config.db"
RAW_LOG = "cluster/raw/config.db-wal"
DATABASE_STATES = ("stable", "unstable", "missing")


class CollectionError(Exception):
    """A node's stream is not a valid collection; the message says what is wrong with it."""


@dataclass
class Collected:
    """A stream that has been read through and found whole."""

    path: Path
    part: str
    node: str
    items: list[Item]
    helper_version: str
    collected_at: str
    complete: bool
    quorate: bool | None
    database: dict[str, Any]
    skipped: list[dict[str, str]]
    warnings: list[str]
    limits: dict[str, int] = field(default_factory=dict)

    def members(self) -> Iterator[tuple[Item, Any]]:
        """Each item with its content as a file object (None for a link), in the stream's order."""
        by_path = {item.path: item for item in self.items}
        with tarfile.open(self.path, mode="r:") as tar:
            for member in tar:
                if member.name == MANIFEST:
                    continue
                yield by_path[member.name], (tar.extractfile(member) if member.isreg() else None)


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise CollectionError(f"The manifest's {what} is not text")
    return value[:MAX_TEXT]


def expected_name(path: str, part: str, node: str) -> bool:
    """Whether a member's name is one this part of this node may carry."""
    if part == "cluster":
        return path.startswith(CLUSTER_PREFIXES)
    return path == f"nodes/{node}/report.json" or path.startswith(f"nodes/{node}/files/")


def read_collection(path: Path, *, part: str, node: str) -> Collected:
    """Check the stream in path, which node answered to collect-config part.

    Raises CollectionError naming the first fault.
    """
    if part not in PARTS:
        raise ValueError(f"No part is called {part!r}")
    try:
        seen, manifest_document = _scan(path, part, node)
    except (tarfile.TarError, EOFError) as exc:
        raise CollectionError(f"The node's answer is not a tar stream: {exc}") from exc
    except ArchiveError as exc:
        raise CollectionError(str(exc)) from exc
    collected = _manifest(path, manifest_document, part, node)
    problems = compare_items(collected.items, list(seen.values()))
    if problems:
        more = f" and {len(problems) - 3} more" if len(problems) > 3 else ""
        raise CollectionError("The node's stream does not match its manifest: " + "; ".join(problems[:3]) + more)
    return collected


def _scan(path: Path, part: str, node: str) -> tuple[dict[str, Item], Any]:
    seen: dict[str, Item] = {}
    document: Any = None
    with tarfile.open(path, mode="r:") as tar:
        for member in tar:
            if document is not None:
                raise CollectionError("The node's stream has members after its manifest")
            if member.name == MANIFEST:
                if not member.isreg() or member.size > MAX_MANIFEST_BYTES:
                    raise CollectionError("The manifest is not a regular file of a size a manifest has")
                try:
                    document = json.loads(tar.extractfile(member).read().decode("utf-8"))
                except ValueError as exc:
                    raise CollectionError(f"The node's manifest is not JSON: {exc}") from exc
                continue
            name = check_member_path(member.name)
            if not expected_name(name, part, node):
                raise CollectionError(f"The node sent {name!r}, which the {part} part of {node} does not hold")
            if name in seen:
                raise CollectionError(f"The node sent {name!r} twice")
            if member.issym():
                seen[name] = Item(name, "link", link=member.linkname)
            elif member.isreg():
                digest, size = hashlib.sha256(), 0
                stream = tar.extractfile(member)
                while True:
                    block = stream.read(COPY_BYTES)
                    if not block:
                        break
                    digest.update(block)
                    size += len(block)
                seen[name] = Item(name, "file", size=size, sha256=digest.hexdigest())
            else:
                raise CollectionError(f"The node sent {name!r}, which is neither a file nor a symbolic link")
    if document is None:
        raise CollectionError("The node's stream has no manifest: it ended before the helper finished")
    return seen, document


def _manifest(path: Path, document: Any, part: str, node: str) -> Collected:
    if not isinstance(document, dict) or document.get("format") != FORMAT:
        raise CollectionError("The node's manifest is not a collection manifest")
    if document.get("version") != VERSION:
        raise CollectionError(f"The node's manifest has the version {document.get('version')!r}, not {VERSION}")
    if document.get("part") != part:
        raise CollectionError(f"The node answered with its {document.get('part')!r} part, not {part!r}")
    name = document.get("node")
    if name != node:
        raise CollectionError(f"The node named {str(name)[:60]!r} in its answer, not {node!r}")
    items_raw = document.get("items")
    if not isinstance(items_raw, list):
        raise CollectionError("The node's manifest lists no items")
    try:
        items = [Item.from_json(record) for record in items_raw]
    except ArchiveError as exc:
        raise CollectionError(str(exc)) from exc
    for item in items:
        if not expected_name(item.path, part, node):
            raise CollectionError(f"The node's manifest lists {item.path!r}, which the {part} part does not hold")
        if item.how not in (None, "restore", "reference"):
            raise CollectionError(f"The node's manifest gives {item.path!r} the mode {item.how!r}")
    if len({item.path for item in items}) != len(items):
        raise CollectionError("The node's manifest lists a member twice")
    database: dict[str, Any] = {}
    quorate: bool | None = None
    if part == "cluster":
        database = document.get("database") if isinstance(document.get("database"), dict) else {}
        if database.get("state") not in DATABASE_STATES:
            raise CollectionError("The node's manifest does not say what became of the database")
        paths = {item.path for item in items}
        if database["state"] == "stable" and RAW_DATABASE not in paths:
            raise CollectionError("The node's manifest calls the database stable but the stream has no copy of it")
        if database["state"] != "stable" and paths & {RAW_DATABASE, RAW_LOG}:
            raise CollectionError("The node sent a database it did not call stable")
        quorate = document.get("quorate") if isinstance(document.get("quorate"), bool) else None
    warnings = [_text(line, "warning") for line in document.get("warnings") or []]
    skipped = [
        {"path": _text(entry.get("path"), "skipped path"), "reason": _text(entry.get("reason"), "skipped reason")}
        for entry in document.get("skipped") or []
        if isinstance(entry, dict)
    ]
    limits = document.get("limits") if isinstance(document.get("limits"), dict) else {}
    return Collected(
        path=path,
        part=part,
        node=node,
        items=items,
        helper_version=_text(document.get("helper_version"), "helper version"),
        collected_at=_text(document.get("collected_at"), "time"),
        complete=document.get("complete") is True,
        quorate=quorate,
        database=database,
        skipped=skipped,
        warnings=warnings,
        limits={key: value for key, value in limits.items() if isinstance(value, int)},
    )
