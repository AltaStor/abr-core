# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The archive of an inventory backup: a gzip-compressed tar with a manifest, sealed with the data key.

The manifest is the last member.
It lists every other member with its size and SHA-256, so a reader that has gone through the whole stream knows that
nothing is missing, added or changed.
Reading never trusts a member's name, type or size before it has been checked here.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import stat
import tarfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator

from .sealing import SealError, SealReader, SealWriter

MANIFEST_NAME = "manifest.json"
MANIFEST_FORMAT = "altastor-inventory-archive"
MANIFEST_VERSION = 1
# A member's name, as the provider's stream names it.
MAX_NAME_BYTES = 255
# The manifest holds a line for every file; a cluster of tens of thousands of files stays far below this.
MAX_MANIFEST_BYTES = 64 << 20
COPY_BYTES = 1 << 20
FILE_TYPES = ("file", "link")


class ArchiveError(Exception):
    """The archive is not what its manifest says, or a member is one that must not be read or written."""


def check_member_path(path: str) -> str:
    """The path of a member when it is relative, clean and short; raises ArchiveError otherwise."""
    if not isinstance(path, str) or not path:
        raise ArchiveError("A member has no name")
    if len(path.encode("utf-8", "surrogateescape")) > MAX_NAME_BYTES:
        raise ArchiveError(f"The member name {path[:60]!r} is longer than {MAX_NAME_BYTES} bytes")
    if "\x00" in path:
        raise ArchiveError(f"The member name {path[:60]!r} has a character that is not allowed")
    if path.startswith("/"):
        raise ArchiveError(f"The member name {path!r} is absolute")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts) or any(
        part in (".", "..") for part in path.replace("\\", "/").split("/")
    ):
        raise ArchiveError(f"The member name {path!r} has an empty part, a dot or ..")
    return path


@dataclass
class Item:
    """What the archive holds about one member: a file with its size and checksum, or a link with its target."""

    path: str
    type: str = "file"
    size: int = 0
    sha256: str = ""
    link: str = ""
    mode: int | None = None
    uid: int | None = None
    gid: int | None = None
    mtime: int | None = None
    how: str | None = None

    def as_json(self) -> dict[str, Any]:
        record: dict[str, Any] = {"path": self.path, "type": self.type}
        if self.type == "file":
            record["size"] = self.size
            record["sha256"] = self.sha256
        else:
            record["link"] = self.link
        for name in ("mode", "uid", "gid", "mtime", "how"):
            value = getattr(self, name)
            if value is not None:
                record[name] = value
        return record

    @classmethod
    def from_json(cls, record: Any) -> "Item":
        if not isinstance(record, dict):
            raise ArchiveError("The manifest has an item that is not an object")
        path = check_member_path(record.get("path"))
        kind = record.get("type")
        if kind not in FILE_TYPES:
            raise ArchiveError(f"The manifest item {path!r} has the type {kind!r}")
        item = cls(path=path, type=kind)
        if kind == "file":
            size, digest = record.get("size"), record.get("sha256")
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise ArchiveError(f"The manifest item {path!r} has no valid size")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ArchiveError(f"The manifest item {path!r} has no valid checksum")
            item.size, item.sha256 = size, digest
        else:
            if not isinstance(record.get("link"), str):
                raise ArchiveError(f"The manifest item {path!r} has no link target")
            item.link = record["link"]
        for name in ("mode", "uid", "gid", "mtime"):
            value = record.get(name)
            if value is not None:
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    raise ArchiveError(f"The manifest item {path!r} has an invalid {name}")
                setattr(item, name, value)
        if record.get("how") is not None:
            item.how = str(record["how"])
        return item


@dataclass
class Manifest:
    """The manifest as a reader sees it: the items, and what the provider and the job put beside them."""

    items: list[Item]
    fields: dict[str, Any] = field(default_factory=dict)

    @property
    def by_path(self) -> dict[str, Item]:
        return {item.path: item for item in self.items}

    def as_json(self) -> dict[str, Any]:
        return {
            "format": MANIFEST_FORMAT,
            "version": MANIFEST_VERSION,
            **self.fields,
            "items": [item.as_json() for item in self.items],
        }


# ---- writing ----------------------------------------------------------------------------------------------------


class _Hashing:
    """Reads a file through to its end and hashes what it gives, so a file is read once."""

    def __init__(self, source: BinaryIO) -> None:
        self.source = source
        self.digest = hashlib.sha256()
        self.size = 0

    def read(self, size: int = -1) -> bytes:
        data = self.source.read(size)
        self.digest.update(data)
        self.size += len(data)
        return data


class ArchiveWriter:
    """Writes the archive into destination, sealed with the data key.

    Add the files, then call finish with what the manifest carries beside the items.
    """

    def __init__(self, destination: BinaryIO, data_key: bytes, *, chunk_bytes: int | None = None) -> None:
        options = {} if chunk_bytes is None else {"chunk_bytes": chunk_bytes}
        self._seal = SealWriter(destination, data_key, **options)
        self._tar = tarfile.open(fileobj=self._seal, mode="w|gz", format=tarfile.PAX_FORMAT)
        self._items: list[Item] = []
        self._paths: set[str] = set()
        self._finished = False

    @property
    def items(self) -> list[Item]:
        """What has been added so far."""
        return list(self._items)

    def _reserve(self, path: str) -> None:
        check_member_path(path)
        if path == MANIFEST_NAME:
            raise ArchiveError(f"{MANIFEST_NAME} is the manifest's own name")
        if path in self._paths:
            raise ArchiveError(f"The member {path!r} is added twice")
        self._paths.add(path)

    def add_file(
        self,
        path: str,
        content: bytes | Path | BinaryIO,
        *,
        size: int | None = None,
        mode: int | None = None,
        uid: int | None = None,
        gid: int | None = None,
        mtime: int | None = None,
        how: str | None = None,
    ) -> Item:
        """Add a file from bytes, from a file on disk, or from a stream whose size is given; it is read once."""
        self._reserve(path)
        info = tarfile.TarInfo(path)
        info.mode, info.mtime = 0o600, mtime or 0
        close = True
        if isinstance(content, (bytes, bytearray)):
            info.size = len(content)
            source: BinaryIO = io.BytesIO(bytes(content))
        elif isinstance(content, Path):
            info.size = content.stat().st_size
            source = content.open("rb")
        else:
            if size is None:
                raise ArchiveError(f"{path} is added from a stream without its size")
            info.size, source, close = size, content, False
        hashing = _Hashing(source)
        try:
            self._tar.addfile(info, hashing)
        finally:
            if close:
                source.close()
        if hashing.size != info.size:
            raise ArchiveError(f"{path} changed while it was added")
        item = Item(
            path,
            "file",
            size=info.size,
            sha256=hashing.digest.hexdigest(),
            mode=mode,
            uid=uid,
            gid=gid,
            mtime=mtime,
            how=how,
        )
        self._items.append(item)
        return item

    def add_link(
        self,
        path: str,
        target: str,
        *,
        mode: int | None = None,
        uid: int | None = None,
        gid: int | None = None,
        mtime: int | None = None,
        how: str | None = None,
    ) -> Item:
        self._reserve(path)
        info = tarfile.TarInfo(path)
        info.type, info.linkname, info.mode, info.mtime = tarfile.SYMTYPE, target, 0o777, mtime or 0
        self._tar.addfile(info)
        item = Item(path, "link", link=target, mode=mode, uid=uid, gid=gid, mtime=mtime, how=how)
        self._items.append(item)
        return item

    def finish(self, fields: dict[str, Any]) -> Manifest:
        """Write the manifest as the last member and close the stream."""
        if self._finished:
            raise ArchiveError("The archive is finished already")
        self._finished = True
        manifest = Manifest(list(self._items), dict(fields))
        data = json.dumps(manifest.as_json(), indent=1, sort_keys=False).encode("utf-8")
        info = tarfile.TarInfo(MANIFEST_NAME)
        info.size, info.mode = len(data), 0o600
        self._tar.addfile(info, io.BytesIO(data))
        self._tar.close()
        self._seal.close()
        return manifest


# ---- reading ----------------------------------------------------------------------------------------------------


class SealedArchive:
    """An archive on disk that is read with its data key.

    Every operation opens the stream again, since a gzip stream is read once.
    """

    def __init__(self, path: Path, data_key: bytes) -> None:
        self.path = path
        self._data_key = data_key

    def _members(self) -> Iterator[tuple[tarfile.TarInfo, Any]]:
        with self.path.open("rb") as stream:
            try:
                sealed = SealReader(stream, self._data_key)
                with tarfile.open(fileobj=sealed, mode="r|gz") as tar:
                    for member in tar:
                        yield member, tar
                sealed.drain()
            except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile) as exc:
                raise SealError(f"The archive cannot be read: {exc}") from exc

    @staticmethod
    def _check_member(member: tarfile.TarInfo) -> str:
        path = check_member_path(member.name)
        if member.isreg() or member.issym():
            return path
        raise ArchiveError(f"The member {path!r} is neither a file nor a symbolic link")

    def verify(self) -> Manifest:
        """Read the whole archive and check it against its manifest: the same members, sizes and checksums.

        Raises ArchiveError listing what differs.
        """
        seen: dict[str, Item] = {}
        manifest: Manifest | None = None
        for member, tar in self._members():
            if manifest is not None:
                raise ArchiveError("The archive has members after its manifest")
            if member.name == MANIFEST_NAME:
                manifest = self._read_manifest(member, tar)
                continue
            path = self._check_member(member)
            if path in seen:
                raise ArchiveError(f"The archive holds {path!r} twice")
            if member.issym():
                seen[path] = Item(path, "link", link=member.linkname)
                continue
            digest, size = hashlib.sha256(), 0
            stream = tar.extractfile(member)
            while True:
                block = stream.read(COPY_BYTES)
                if not block:
                    break
                digest.update(block)
                size += len(block)
            seen[path] = Item(path, "file", size=size, sha256=digest.hexdigest())
        if manifest is None:
            raise ArchiveError("The archive has no manifest")
        problems = compare_items(manifest.items, list(seen.values()))
        if problems:
            more = f" and {len(problems) - 5} more" if len(problems) > 5 else ""
            raise ArchiveError("The archive does not match its manifest: " + "; ".join(problems[:5]) + more)
        return manifest

    @staticmethod
    def _read_manifest(member: tarfile.TarInfo, tar: Any) -> Manifest:
        if not member.isreg() or member.size > MAX_MANIFEST_BYTES:
            raise ArchiveError("The manifest is not a regular file of a size a manifest has")
        try:
            document = json.loads(tar.extractfile(member).read().decode("utf-8"))
        except ValueError as exc:
            raise ArchiveError(f"The manifest is not JSON: {exc}") from exc
        if not isinstance(document, dict) or document.get("format") != MANIFEST_FORMAT:
            raise ArchiveError("The manifest is not an inventory backup's manifest")
        if document.get("version") != MANIFEST_VERSION:
            raise ArchiveError(
                f"The manifest has the version {document.get('version')!r}, which this server cannot read"
            )
        raw_items = document.get("items")
        if not isinstance(raw_items, list):
            raise ArchiveError("The manifest lists no items")
        items = [Item.from_json(record) for record in raw_items]
        names = [item.path for item in items]
        if len(set(names)) != len(names):
            raise ArchiveError("The manifest lists a member twice")
        fields = {name: value for name, value in document.items() if name not in ("format", "version", "items")}
        return Manifest(items, fields)

    def read_file(self, path: str, *, manifest: Manifest | None = None, limit: int = 64 << 20) -> bytes:
        """The content of one file.

        With the manifest of a verified archive the content is checked against it as well.
        Raises KeyError when the archive has no such file.
        """
        check_member_path(path)
        found: bytes | None = None
        for member, tar in self._members():
            if member.name == path and member.isreg():
                if member.size > limit:
                    raise ArchiveError(f"{path} is {member.size} bytes, more than the {limit} the caller takes")
                found = tar.extractfile(member).read()
        if found is None:
            raise KeyError(path)
        if manifest is not None:
            item = manifest.by_path.get(path)
            if item is None or item.sha256 != hashlib.sha256(found).hexdigest():
                raise ArchiveError(f"{path} differs from its checksum")
        return found

    def read_files(self, paths: set[str], manifest: Manifest, *, limit: int = 1 << 20) -> dict[str, bytes]:
        """The content of the regular files named, read in one pass and checked against the manifest.

        A file larger than limit, or one the archive does not hold, is left out of the answer.
        """
        by_path = manifest.by_path
        found: dict[str, bytes] = {}
        for member, tar in self._members():
            if member.name not in paths or not member.isreg() or member.size > limit:
                continue
            content = tar.extractfile(member).read()
            item = by_path.get(member.name)
            if item is None or item.sha256 != hashlib.sha256(content).hexdigest():
                raise ArchiveError(f"{member.name} differs from its checksum")
            found[member.name] = content
        return found

    def export(
        self, destination: BinaryIO, manifest: Manifest, *, select: Callable[[str], bool] | None = None
    ) -> "Extraction":
        """Write the selected members into destination as a gzip-compressed tar in clear, for a download.

        Each member gets the mode, owner and time the manifest records, without set-user-id, set-group-id or sticky
        bits; links stay links. The archive's own manifest is not written. The receiver extracts with its own checks.
        """
        by_path = manifest.by_path
        result = Extraction()
        with tarfile.open(fileobj=destination, mode="w|gz", format=tarfile.PAX_FORMAT) as out:
            for member, tar in self._members():
                if member.name == MANIFEST_NAME:
                    continue
                path = self._check_member(member)
                if select is not None and not select(path):
                    continue
                item = by_path.get(path)
                if item is None:
                    raise ArchiveError(f"{path} is not in the manifest")
                info = tarfile.TarInfo(path)
                info.mtime = item.mtime or 0
                info.uid, info.gid = item.uid or 0, item.gid or 0
                if member.issym():
                    info.type, info.linkname, info.mode = tarfile.SYMTYPE, member.linkname, 0o777
                    out.addfile(info)
                    result.links += 1
                    continue
                info.mode = item.mode & 0o777 if item.mode is not None else 0o600
                info.size = member.size
                out.addfile(info, tar.extractfile(member))
                result.files += 1
                result.bytes += member.size
        return result

    def extract(
        self, target: Path, *, select: Callable[[str], bool] | None = None, manifest: Manifest | None = None
    ) -> "Extraction":
        """Write the selected members under target; verify the archive first unless its manifest is given.

        A member whose name leaves target is refused by name, and a link whose target leaves it is not made.
        """
        manifest = manifest or self.verify()
        by_path = manifest.by_path
        root = target.resolve()
        root.mkdir(parents=True, exist_ok=True)
        result = Extraction()
        for member, tar in self._members():
            if member.name == MANIFEST_NAME:
                continue
            path = self._check_member(member)
            if select is not None and not select(path):
                continue
            item = by_path[path]
            destination = _inside(root, path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if member.issym():
                if _link_stays_inside(root, destination, member.linkname):
                    _remove_existing(destination)
                    os.symlink(member.linkname, destination)
                    result.links += 1
                else:
                    result.skipped_links.append((path, member.linkname))
                continue
            _remove_existing(destination)
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "wb") as out:
                stream = tar.extractfile(member)
                while True:
                    block = stream.read(COPY_BYTES)
                    if not block:
                        break
                    out.write(block)
            if item.mode is not None:
                # No set-user-id, set-group-id or sticky bits, whatever the node had
                os.chmod(destination, item.mode & 0o777)
            result.files += 1
            result.bytes += item.size
        return result


@dataclass
class Extraction:
    files: int = 0
    links: int = 0
    bytes: int = 0
    # Links that point outside the target: not made, listed here with where they pointed
    skipped_links: list[tuple[str, str]] = field(default_factory=list)


def compare_items(expected: list[Item], actual: list[Item]) -> list[str]:
    """What differs between the items a manifest lists and the members an archive holds, as short sentences."""
    problems: list[str] = []
    wanted = {item.path: item for item in expected}
    found = {item.path: item for item in actual}
    for path in sorted(wanted.keys() - found.keys()):
        problems.append(f"{path} is missing")
    for path in sorted(found.keys() - wanted.keys()):
        problems.append(f"{path} is not in the manifest")
    for path in sorted(wanted.keys() & found.keys()):
        one, two = wanted[path], found[path]
        if one.type != two.type:
            problems.append(f"{path} is a {two.type}, the manifest says {one.type}")
        elif one.type == "link" and one.link != two.link:
            problems.append(f"{path} links to another target than the manifest says")
        elif one.type == "file" and (one.size != two.size or one.sha256 != two.sha256):
            problems.append(f"{path} differs from its checksum")
    return problems


def _inside(root: Path, path: str) -> Path:
    """The place of a member under root; raises ArchiveError when the name or a link on its way leads out."""
    candidate = root / path
    resolved = candidate.parent.resolve() / candidate.name
    if resolved.parent != root and root not in resolved.parents:
        raise ArchiveError(f"The member {path!r} would be written outside the target")
    return candidate


def _link_stays_inside(root: Path, destination: Path, target: str) -> bool:
    if target.startswith("/") or "\x00" in target:
        return False
    resolved = Path(os.path.normpath(destination.parent / target))
    return resolved == root or root in resolved.parents


def _remove_existing(destination: Path) -> None:
    try:
        mode = os.lstat(destination).st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode):
        raise ArchiveError(f"{destination.name} is a directory where a file is to be written")
    os.unlink(destination)
