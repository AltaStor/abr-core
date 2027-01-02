# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The file-level restore worker: one process per FLR session, started by abr-core as the service user.

It serves each disk of a restore point with its own nbdkit and nbdkit-abr-plugin on a Unix socket, attaches the
sockets as read-only NBD drives of one libguestfs appliance, inspects the guest's operating systems and mounts every
file system it can read, read-only, each at a mount point of its own. What mounting writes, such as a journal's
replay, lands in the appliance's overlay in the session's folder, never in the repository.

abr-core talks to it over a socket pair in JSON lines. A command {"id": N, "cmd": NAME, ...} gets one answer,
{"id": N, "ok": true, "result": {...}} or {"id": N, "ok": false, "error": {"code": CODE, "message": TEXT}}, and the
worker sends events {"event": NAME, ...} of its own. The first command is open, with the disks and the settings. An
archive command comes with the write end of a pipe, passed with SCM_RIGHTS, and the tar.gz or zip stream goes there.
Commands run one at a time; cancel and close are taken at once, and a command that arrives while an archive is
being written is answered busy.

The worker ends when it is closed, when the socket pair closes because abr-core went away, and on SIGTERM. Its
nbdkits end with it, libguestfs's recovery process stops qemu if the worker is killed, and the session's folder is
removed on the way out.

This file needs only the standard library and Debian's python3-guestfs. It runs with the system Python in isolated
mode, apart from abr-core's own packages and virtual environment.
"""

from __future__ import annotations

import argparse
import base64
import bisect
import collections
import contextlib
import fnmatch
import json
import os
import posixpath
import queue
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import threading
import time
import traceback
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

PROTOCOL = 1

PAGE_LIMIT = 1000
FIND_RESULTS, FIND_RESULTS_MAX = 1000, 10_000
FIND_SECONDS, FIND_SECONDS_MAX = 60, 600
SIZE_SECONDS, SIZE_SECONDS_MAX = 60, 600
SELECTION_MAX = 10_000
# Hard limits of the commands that make one libguestfs call or a few; find and size get their own time plus a grace.
COMMAND_SECONDS = {"list": 60, "entry": 60, "volumes": 10}
OPEN_SECONDS = 300
GRACE_SECONDS = 30
ARCHIVE_STALL_SECONDS = 300
CLOSE_SECONDS = 20
PROGRESS_SECONDS = 2
SOCKET_WAIT_SECONDS = 60
# Partitions without a file system are listed only from this size: smaller ones are BIOS boot or Microsoft reserved.
UNKNOWN_LISTED_BYTES = 256 << 20
READ_BLOCK = 1 << 20
# The fastest level for both formats: the default ones would hold a download below the speed of the disks.
COMPRESS_LEVEL = 1
LINK_HOPS = 40
LEADS_OUT = re.compile(r"(?:\A|(?<=[/\\]))\.{1,2}(?= *(?:[/\\]|\Z))|\A[/\\]|(?<=\A[A-Za-z]):")
# Where the libguestfs daemon mounts file systems in the appliance; ntfs-3g writes junctions as links below it.
SYSROOT = "/sysroot"
LISTED_ISSUES = 100
SECRET_PARAMETERS = ("key", "secret-key")
NAME_CACHE_FOLDERS = 8

# libguestfs's messages end with the error's text, which names the cause.
GUEST_ERRORS = (
    ("No such file or directory", "not_found"),
    ("Not a directory", "not_a_folder"),
    ("Is a directory", "is_a_folder"),
    ("Too many levels of symbolic links", "link_loop"),
    ("Input/output error", "io_error"),
    ("Operation not supported", "not_supported"),
    ("cancelled", "cancelled"),
)

LOCKED_TYPES = {"crypto_luks": "a LUKS encrypted volume", "bitlocker": "a BitLocker encrypted volume"}
UNSUPPORTED_TYPES = {
    "refs": "ReFS, which Linux cannot read",
    "zfs_member": "a ZFS pool member, which libguestfs cannot read",
    "vmfs": "VMFS, which libguestfs cannot read",
}
SKIPPED_TYPES = {"swap", "lvm2_member", "linux_raid_member"}


class WorkerError(Exception):
    """A failure that the answer reports with a code and a message for the user."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def bad_request(message: str) -> WorkerError:
    return WorkerError("bad_request", message)


def guest_error(exc: BaseException, what: str) -> WorkerError:
    """The answer for a failed libguestfs call about what, a path or an action as the user knows it."""
    if isinstance(exc, WorkerError):
        return exc
    if isinstance(exc, (UnicodeDecodeError, UnicodeEncodeError)):
        return WorkerError("unreadable_name", f"{what}: holds names that are not UTF-8")
    text = str(exc).strip()
    reason = text.rsplit(": ", 1)[-1] if ": " in text else text
    for needle, code in GUEST_ERRORS:
        if needle in text:
            return WorkerError(code, f"{what}: {reason}")
    return WorkerError("failed", f"{what}: {text}")


# ---- paths and names ---------------------------------------------------------------------------------------------


def normalize(path: Any) -> str:
    """A path inside a volume in its plain form: absolute, without ., .. or repeated slashes."""
    if not isinstance(path, str) or "\0" in path:
        raise bad_request("A path is a string without NUL characters")
    norm = posixpath.normpath("/" + path.lstrip("/"))
    return "/" + norm.lstrip("/")


def join(base: str, name: str) -> str:
    return base.rstrip("/") + "/" + name if base not in ("", "/") else ("/" + name if base == "/" else name)


def parents(name: str) -> set[str]:
    return {name[:at] for at, sign in enumerate(name) if sign == "/" and at}


def safe_name(name: str) -> str:
    return LEADS_OUT.sub(lambda found: "_" * len(found[0]), name)


def sort_key(name: str) -> tuple[str, str]:
    """Names sort without case first, as file browsers show them, and by case after it."""
    return (name.casefold(), name)


def kind(mode: int) -> str:
    for test, name in (
        (stat.S_ISREG, "file"),
        (stat.S_ISDIR, "folder"),
        (stat.S_ISLNK, "link"),
        (stat.S_ISBLK, "block"),
        (stat.S_ISCHR, "char"),
        (stat.S_ISFIFO, "fifo"),
        (stat.S_ISSOCK, "socket"),
    ):
        if test(mode):
            return name
    return "unknown"


READDIR_KINDS = {"r": "file", "d": "folder", "l": "link", "b": "block", "c": "char", "f": "fifo", "s": "socket"}


def nanoseconds(st: dict, which: str) -> int:
    return int(st[f"st_{which}_sec"]) * 1_000_000_000 + int(st[f"st_{which}_nsec"])


def summary(name: str, st: dict, link: str | None = None) -> dict:
    entry = {
        "name": name,
        "type": kind(int(st["st_mode"])),
        "size": int(st["st_size"]),
        "mode": int(st["st_mode"]) & 0o7777,
        "uid": int(st["st_uid"]),
        "gid": int(st["st_gid"]),
        "mtime_ns": nanoseconds(st, "mtime"),
        "atime_ns": nanoseconds(st, "atime"),
        "ctime_ns": nanoseconds(st, "ctime"),
    }
    if link is not None:
        entry["link"] = link
    return entry


@dataclass(frozen=True)
class Name:
    """A name read from a folder. A name that is not UTF-8 shows with replacement characters and cannot be opened,
    since libguestfs's Python binding takes only UTF-8: its folder's archive still carries it."""

    text: str
    readable: bool = True


def decode_names(raw: bytes) -> list[Name]:
    names: list[Name] = []
    for item in raw.split(b"\0"):
        if not item or item in (b".", b".."):
            continue
        try:
            names.append(Name(item.decode("utf-8")))
        except UnicodeDecodeError:
            names.append(Name(item.decode("utf-8", "replace"), readable=False))
    names.sort(key=lambda name: sort_key(name.text))
    return names


def name_matcher(pattern: Any, case_sensitive: bool) -> Callable[[str], bool]:
    """A test of names against a find pattern: a glob, or text that a name contains when it has no wildcard."""
    if not isinstance(pattern, str) or not pattern.strip() or "/" in pattern or "\0" in pattern:
        raise bad_request("A find pattern is a name or a glob such as *.conf, without slashes")
    pattern = pattern.strip()
    if not any(char in pattern for char in "*?["):
        pattern = f"*{pattern}*"
    if case_sensitive:
        return lambda name: fnmatch.fnmatchcase(name, pattern)
    folded = pattern.casefold()
    return lambda name: fnmatch.fnmatchcase(name.casefold(), folded)


def bounded(message: dict, key: str, default: int, maximum: int) -> int:
    value = message.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise bad_request(f"{key} is a whole number from 1")
    return min(value, maximum)


def tar_errors(text: str) -> list[tuple[str, str]]:
    """The members GNU tar could not read, from the message of a failed tar_out, as paths below its folder."""
    found = []
    for line in text.splitlines():
        match = re.search(r"tar: \./(.*?): (.+)$", line)
        if match:
            found.append((match.group(1), match.group(2)))
    return found


# ---- archives ----------------------------------------------------------------------------------------------------


class Output:
    """The archive's pipe: counts what was written, notices a cancel and reports progress."""

    def __init__(
        self, fd: int, cancelled: threading.Event, progress: Callable[[int], None] | None = None
    ) -> None:
        self.fd = fd
        self.closed = False
        self.cancelled = cancelled
        self.progress = progress
        self.written = 0
        self.progress_at = time.monotonic()
        self.reported_at = self.progress_at

    def write(self, data: bytes) -> int:
        if self.closed:
            # A writer abandoned after a failure flushes from its finalizer: the pipe is gone, and its number may
            # belong to another file by then.
            return len(data)
        if self.cancelled.is_set():
            raise WorkerError("cancelled", "The archive was cancelled")
        # A compressor may give nothing for what it took, which is progress too: the archive is not stalled.
        self.progress_at = time.monotonic()
        view = memoryview(data)
        while view:
            if self.cancelled.is_set():
                raise WorkerError("cancelled", "The archive was cancelled")
            try:
                count = os.write(self.fd, view)
            except BrokenPipeError:
                raise WorkerError("broken_pipe", "The reader of the archive went away") from None
            view = view[count:]
            self.written += count
            self.progress_at = time.monotonic()
        if self.progress and self.progress_at - self.reported_at >= PROGRESS_SECONDS:
            self.reported_at = self.progress_at
            self.progress(self.written)
        return len(data)

    def tell(self) -> int:
        return self.written

    def flush(self) -> None:
        pass

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            os.close(self.fd)


def renamed(info: tarfile.TarInfo, prefix: str) -> tarfile.TarInfo | None:
    """A member of a tar_out stream with its name, and a hard link's target, moved below prefix.

    tar_out names members ./PATH from the folder it was given; the folder itself is "." and is left out when prefix
    is empty. Symbolic links keep their targets, which belong to the guest. Records that name the member in the pax
    header would win over the new name, so they go.
    """

    def moved(name: str) -> str:
        relative = name[2:] if name.startswith("./") else ("" if name in (".", "./") else name)
        return safe_name(join(prefix, relative.rstrip("/"))) if relative else prefix

    name = moved(info.name)
    if not name:
        return None
    info.name = name
    for record in ("path", "linkpath"):
        info.pax_headers.pop(record, None)
    for record in [key for key in info.pax_headers if key.startswith("GNU.sparse.")]:
        del info.pax_headers[record]
    if info.islnk():
        info.linkname = moved(info.linkname)
    return info


class GzipOutput:
    """Compresses what is written to it with gzip, into an Output.

    tarfile's own "w|gz" would hold back a block of compressed data, which is hundreds of megabytes of a file that
    compresses well: the download would start late and notice a cancel late.
    """

    def __init__(self, out: Output) -> None:
        self.out = out
        self.packer = zlib.compressobj(COMPRESS_LEVEL, zlib.DEFLATED, zlib.MAX_WBITS | 16)

    def write(self, data: bytes) -> int:
        self.out.write(self.packer.compress(data))
        return len(data)

    def finish(self) -> None:
        self.out.write(self.packer.flush())


class TarWriter:
    """A pax tar stream, as GNU tar writes it with owners, times, extended attributes, ACLs and SELinux labels,
    compressed with gzip."""

    format = "tar.gz"

    def __init__(self, out: Output, items: list[Item]) -> None:
        self.system = ""
        self.depth = 0
        self.depth_at: dict[tuple[str, str], int] = {}
        self.depth_from: dict[str, int] = {}
        for item in items:
            place, depth = item.archive_name, len(item.volume.archive_root)
            at = (item.volume.os, place)
            self.depth_at[at] = max(depth, self.depth_at.get(at, 0))
            for path in (place, *parents(place)):
                self.depth_from[path] = max(depth, self.depth_from.get(path, 0))
        self.targets: dict[str, str] = {}
        self.links: set[str] = set()
        self.gzip = GzipOutput(out)
        self.tar = tarfile.open(
            fileobj=self.gzip, mode="w|", format=tarfile.PAX_FORMAT, encoding="utf-8", errors="surrogateescape",
            bufsize=READ_BLOCK,
        )
        self.tar.copybufsize = READ_BLOCK

    def begin(self, item: Item) -> None:
        self.system = item.volume.os
        self.depth = len(item.volume.archive_root)
        self.targets = {}

    def add(self, info: tarfile.TarInfo, data: Any) -> str | None:
        """Writes a member; answers why it was left out, or None."""
        if info.islnk() and info.linkname in self.targets and info.linkname not in self.links:
            info.type, info.linkname = tarfile.SYMTYPE, self.targets[info.linkname]
        is_link = info.issym() or (info.islnk() and info.linkname in self.targets)
        if is_link:
            self.targets[info.name] = info.linkname if info.issym() else self.targets[info.linkname]
            if self.volume_mounted_at(info.name):
                return "a symbolic link in the place of files of another volume"
        if self.links and self.goes_through_link(info):
            return "its path in the archive leads through a symbolic link"
        if is_link:
            self.links.add(info.name)
        if info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.CONTTYPE):
            info.size = 0
        self.tar.addfile(info, data)
        return None

    def volume_mounted_at(self, name: str) -> bool:
        depths = [self.depth_at.get((self.system, path), 0) for path in parents(name)]
        return max([self.depth_from.get(name, 0), *depths]) > self.depth

    def goes_through_link(self, info: tarfile.TarInfo) -> bool:
        paths = {info.name, *parents(info.name)}
        if info.islnk():
            paths |= parents(info.linkname) | ({info.linkname} - self.targets.keys())
        return not paths.isdisjoint(self.links)

    def close(self) -> None:
        self.tar.close()
        self.gzip.finish()


ZIP_EPOCH, ZIP_LAST = (1980, 1, 1, 0, 0, 0), (2107, 12, 31, 23, 59, 58)


def zip_time(mtime: float) -> tuple[int, int, int, int, int, int]:
    moment = tuple(time.gmtime(max(0, int(mtime)))[:6])
    return max(ZIP_EPOCH, min(ZIP_LAST, moment))  # type: ignore[return-value]


def zip_name(name: str) -> str:
    # Names that are not UTF-8 get replacement characters: zip has no way to carry their bytes.
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


class ZipWriter:
    """A zip stream with times, written with data descriptors, since the pipe cannot seek, and ZIP64 when needed."""

    format = "zip"

    def __init__(self, out: Output, compression: str) -> None:
        method = zipfile.ZIP_DEFLATED if compression == "deflate" else zipfile.ZIP_STORED
        self.method = method
        self.zip = zipfile.ZipFile(out, "w", compression=method, compresslevel=COMPRESS_LEVEL if method else None,
                                   allowZip64=True)

    def begin(self, item: Item) -> None:
        pass

    def _info(self, name: str, info: tarfile.TarInfo, kind_bits: int) -> zipfile.ZipInfo:
        entry = zipfile.ZipInfo(zip_name(name), zip_time(info.mtime))
        entry.external_attr = ((kind_bits | (info.mode & 0o7777)) << 16) | (0x10 if kind_bits == stat.S_IFDIR else 0)
        # The extended timestamp gives unzip the modification time in UTC, which the DOS time cannot hold.
        entry.extra = struct.pack("<HHBl", 0x5455, 5, 1, min(max(0, int(info.mtime)), 0x7FFFFFFF))
        entry.create_system = 3
        return entry

    def add(self, info: tarfile.TarInfo, data: Any) -> str | None:
        if info.isdir():
            self.zip.writestr(self._info(info.name.rstrip("/") + "/", info, stat.S_IFDIR), b"")
            return None
        if info.isreg():
            entry = self._info(info.name, info, stat.S_IFREG)
            entry.compress_type = self.method
            entry.file_size = info.size
            with self.zip.open(entry, "w") as target:
                shutil.copyfileobj(data, target, READ_BLOCK)
            return None
        if info.issym():
            return "a symbolic link, which zip does not keep"
        if info.islnk():
            return "hardlink"
        return "a device, pipe or socket, which zip does not keep"

    def close(self) -> None:
        self.zip.close()


@dataclass
class ArchiveTally:
    files: int = 0
    folders: int = 0
    links: int = 0
    data_bytes: int = 0
    skipped: list[dict] = field(default_factory=list)
    skipped_count: int = 0
    errors: list[dict] = field(default_factory=list)
    error_count: int = 0

    def count(self, info: tarfile.TarInfo) -> None:
        if info.isdir():
            self.folders += 1
        elif info.issym():
            self.links += 1
        elif info.isreg() or info.islnk():
            self.files += 1
            self.data_bytes += info.size if info.isreg() else 0

    def skip(self, path: str, reason: str) -> None:
        self.skipped_count += 1
        if len(self.skipped) < LISTED_ISSUES:
            self.skipped.append({"path": path, "reason": reason})

    def error(self, path: str, message: str) -> None:
        self.error_count += 1
        if len(self.errors) < LISTED_ISSUES:
            self.errors.append({"path": path, "message": message})


# ---- volumes -----------------------------------------------------------------------------------------------------


@dataclass
class Volume:
    """One file system the session found, mounted read-only at mount in the appliance when it can be read."""

    id: str
    device: str
    type: str
    label: str = ""
    uuid: str = ""
    size: int = 0
    used: int | None = None
    subvolume: str = ""
    mountpoint: str = ""
    drive: str = ""
    os: str = ""
    state: str = "unreadable"
    reason: str = ""
    notes: list[str] = field(default_factory=list)
    mount: str = ""
    archive_root: str = ""

    def guest_link(self, target: str) -> str:
        """A link's target as the guest means it. ntfs-3g turns a junction inside the volume into an absolute link
        through the volume's mount point in the appliance, which becomes a path from the volume's root again."""
        own = SYSROOT + self.mount
        if self.mount and (target == own or target.startswith(own + "/")):
            return target[len(own):] or "/"
        return target

    def public(self) -> dict:
        found = {
            "id": self.id,
            "device": self.device,
            "type": self.type,
            "label": self.label,
            "uuid": self.uuid,
            "size": self.size,
            "used": self.used,
            "state": self.state,
        }
        for key in ("subvolume", "mountpoint", "drive", "os", "reason"):
            value = getattr(self, key)
            if value:
                found[key] = value
        if self.notes:
            found["notes"] = list(self.notes)
        return found


def device_order(device: str) -> list:
    """Natural order of devices: /dev/sda2 before /dev/sda10, and partitions before logical volumes."""
    plain = device[len("btrfsvol:"):] if device.startswith("btrfsvol:") else device
    group = 0 if re.match(r"/dev/[a-z]+d[a-z]+\d*$", plain) else 1
    return [group] + [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", device)]


def view_order(volume: Volume) -> tuple:
    if volume.drive:
        return (0, volume.drive.upper(), [])
    if volume.mountpoint:
        return (1, volume.mountpoint, [])
    return (2, "", device_order(volume.device))


def archive_roots(volumes: list[Volume]) -> None:
    """Where each volume's files go in an archive: the guest's own paths, C/... for drive letters, and
    volumes/NAME/... for volumes that have neither."""
    taken: set[str] = set()
    for volume in volumes:
        if volume.drive:
            root = volume.drive.upper()
        elif volume.mountpoint:
            root = safe_name(volume.mountpoint.strip("/"))
        else:
            base = volume.label or posixpath.basename(volume.device.split(":", 1)[-1]) or volume.id
            if volume.subvolume:
                base = f"{base}-{volume.subvolume}"
            root = "volumes/" + safe_name(re.sub(r"[^\w.@+-]", "_", base))
        if root in taken:
            root = f"{root}-{volume.id}" if root else f"volumes/{volume.id}"
        taken.add(root)
        volume.archive_root = root


@dataclass
class Item:
    """One entry of a selection, resolved inside its volume."""

    volume: Volume
    path: str
    stat: dict

    @property
    def mount_path(self) -> str:
        return self.volume.mount + ("" if self.path == "/" else self.path)

    @property
    def archive_name(self) -> str:
        if self.path == "/":
            return self.volume.archive_root
        return safe_name(join(self.volume.archive_root, self.path.lstrip("/")))

    @property
    def is_folder(self) -> bool:
        return stat.S_ISDIR(int(self.stat["st_mode"]))


def without_nested(items: list[Item]) -> list[Item]:
    """The selection without entries that a selected folder already holds, and without repeats."""
    kept: list[Item] = []
    for item in sorted(items, key=lambda entry: (entry.volume.id, entry.path)):
        inside = any(
            other.volume is item.volume
            and other.is_folder
            and (other.path == "/" or item.path == other.path or item.path.startswith(other.path + "/"))
            for other in kept
        )
        if not inside and not any(other.volume is item.volume and other.path == item.path for other in kept):
            kept.append(item)
    return kept


# ---- disks -------------------------------------------------------------------------------------------------------


@dataclass
class DiskServer:
    name: str
    process: subprocess.Popen
    socket: str
    log: str


def log_tail(path: str, limit: int = 2000) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - limit))
            return handle.read().decode("utf-8", "replace").strip()
    except OSError:
        return ""


def plugin_command(disk: dict, spec: dict, socket_path: str) -> tuple[list[str], dict[str, str]]:
    """nbdkit's command line for one disk, read-only on a Unix socket, with the plugin's block cache; and the
    secrets it reads from pipes."""
    parameters = [str(item) for item in disk.get("parameters") or []]
    if not parameters:
        raise bad_request(f"Disk {disk.get('name')} has no plugin parameters")
    given = {item.split("=", 1)[0] for item in parameters}
    if given & set(SECRET_PARAMETERS):
        raise bad_request("The key and the S3 secret key come in secrets, never among the parameters")
    for key, value in (
        ("read-mode", "cache"),
        ("cache-size", spec.get("cache_size")),
        ("cache-chunks", spec.get("cache_chunks")),
    ):
        if key not in given and value not in (None, ""):
            parameters.append(f"{key}={value}")
    secrets = {str(key): str(value) for key, value in (disk.get("secrets") or {}).items()}
    if set(secrets) - set(SECRET_PARAMETERS):
        raise bad_request(f"Secrets are {' and '.join(SECRET_PARAMETERS)} only")
    command = [
        str(spec.get("nbdkit") or "nbdkit"), "-f", "-r", "-U", socket_path, "--exit-with-parent",
        str(spec["plugin"]), *parameters,
    ]
    return command, secrets


def start_disk(index: int, disk: dict, spec: dict, work: str) -> DiskServer:
    name = str(disk.get("name") or f"disk {index}")
    socket_path = os.path.join(work, f"disk{index}.sock")
    if len(socket_path.encode()) > 100:
        raise WorkerError("open_failed", f"The session folder {work} is too long a path for a socket")
    command, secrets = plugin_command(disk, spec, socket_path)
    readers: list[int] = []
    for key, value in secrets.items():
        reader, writer = os.pipe()
        os.write(writer, value.encode())
        os.close(writer)
        command.append(f"{key}=-{reader}")
        readers.append(reader)
    log = os.path.join(work, f"nbdkit{index}.log")
    try:
        with open(log, "wb") as output:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, pass_fds=readers
            )
    except OSError as exc:
        raise WorkerError("open_failed", f"nbdkit for disk {name} did not start: {exc}") from None
    finally:
        for reader in readers:
            os.close(reader)
    deadline = time.monotonic() + SOCKET_WAIT_SECONDS
    while not os.path.exists(socket_path):
        if process.poll() is not None:
            raise WorkerError(
                "open_failed", f"nbdkit for disk {name} ended with code {process.returncode}: {log_tail(log)}"
            )
        if time.monotonic() > deadline:
            process.kill()
            raise WorkerError("open_failed", f"nbdkit for disk {name} did not open its socket")
        time.sleep(0.05)
    return DiskServer(name=name, process=process, socket=socket_path, log=log)


def kvm_state() -> str:
    """Why KVM cannot be used, or an empty string when /dev/kvm opens."""
    try:
        os.close(os.open("/dev/kvm", os.O_RDWR | os.O_CLOEXEC))
        return ""
    except OSError as exc:
        return exc.strerror or str(exc)


# ---- the protocol ------------------------------------------------------------------------------------------------


class Channel:
    """JSON lines on the socket pair, with file descriptors passed alongside."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.lock = threading.Lock()
        self.buffer = b""
        self.fds: collections.deque[int] = collections.deque()

    def send(self, message: dict) -> None:
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode()
        with self.lock:
            try:
                self.sock.sendall(data)
            except OSError:
                pass

    def receive(self) -> Iterator[dict]:
        """Messages until the other end closes; a line that is not JSON is answered by the caller as bad."""
        while True:
            while b"\n" in self.buffer:
                line, _, self.buffer = self.buffer.partition(b"\n")
                if line.strip():
                    try:
                        message = json.loads(line)
                    except ValueError:
                        message = None
                    yield message if isinstance(message, dict) else {"cmd": None}
            try:
                data, fds, _flags, _address = socket.recv_fds(self.sock, 1 << 16, 16)
            except OSError:
                return
            self.fds.extend(fds)
            if not data:
                return
            self.buffer += data

    def take_fd(self) -> int | None:
        return self.fds.popleft() if self.fds else None


@dataclass
class Running:
    id: Any
    cmd: str
    started: float
    limit: float
    output: Output | None = None
    cancelled_at: float | None = None


# ---- the session -------------------------------------------------------------------------------------------------


class Appliance:
    """The libguestfs handle and the disks of a worker, with the folder that goes at the end."""

    def __init__(self, emit: Callable[..., None]) -> None:
        self.emit = emit
        self.g: Any = None
        self.servers: list[DiskServer] = []
        self.work = ""
        self.qemu_pid = 0
        self.kvm = True
        self.cancelled = threading.Event()
        self.running: Running | None = None

    def kill(self) -> None:
        """Stops qemu and the nbdkits at once and removes the session's folder: the way out when the handle hangs."""
        if self.qemu_pid:
            with contextlib.suppress(OSError):
                os.kill(self.qemu_pid, signal.SIGKILL)
        for server in self.servers:
            with contextlib.suppress(OSError):
                server.process.kill()
        if self.work:
            shutil.rmtree(self.work, ignore_errors=True)

    def shutdown(self) -> None:
        if self.g is not None:
            with contextlib.suppress(Exception):
                self.g.close()
            self.g = None
        for server in self.servers:
            with contextlib.suppress(OSError):
                server.process.terminate()
        for server in self.servers:
            try:
                server.process.wait(10)
            except subprocess.TimeoutExpired:
                server.process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    server.process.wait(5)
        if self.work:
            shutil.rmtree(self.work, ignore_errors=True)


class Session(Appliance):
    """The disks and the volumes of one FLR session, used from the engine thread only."""

    def __init__(self, emit: Callable[..., None]) -> None:
        super().__init__(emit)
        self.volumes: list[Volume] = []
        self.systems: list[dict] = []
        self.names: collections.OrderedDict[str, list[Name]] = collections.OrderedDict()

    # Open

    def open(self, message: dict) -> dict:
        spec = message
        disks = spec.get("disks")
        if not isinstance(disks, list) or not disks or not all(isinstance(disk, dict) for disk in disks):
            raise bad_request("open needs the disks of the restore point")
        if not spec.get("plugin"):
            raise bad_request("open needs the path of nbdkit-abr-plugin")
        work = str(spec.get("work_dir") or "")
        if not os.path.isabs(work) or not os.path.isdir(work):
            raise bad_request("open needs the session's folder, an absolute path that exists")
        self.work = work
        overlays = os.path.join(work, "tmp")
        os.makedirs(overlays, mode=0o700, exist_ok=True)

        times: dict[str, float] = {}
        started = time.monotonic()
        self.emit("stage", stage="disks")
        for index, disk in enumerate(disks):
            self.servers.append(start_disk(index, disk, spec, work))
        times["disks"] = round(time.monotonic() - started, 2)

        import guestfs  # Debian's python3-guestfs, in the system Python only

        g = guestfs.GuestFS(python_return_dict=True, close_on_exit=False)
        self.g = g
        g.set_autosync(False)
        g.set_tmpdir(overlays)
        if spec.get("cache_dir"):
            g.set_cachedir(str(spec["cache_dir"]))
        g.set_memsize(int(spec.get("memsize") or 512))
        why = "turned off for this session" if spec.get("kvm") == "off" else kvm_state()
        if why:
            self.kvm = False
            g.set_backend_settings(["force_tcg"])
            self.emit(
                "log", level="warning",
                message=f"KVM is not available ({why}): the session runs under TCG emulation, which opens and reads "
                "3 to 10 times slower",
            )
        for server in self.servers:
            g.add_drive_opts("", readonly=True, format="raw", protocol="nbd", server=[f"unix:{server.socket}"])
        self.emit("stage", stage="launch")
        mark = time.monotonic()
        try:
            g.launch()
        except RuntimeError as exc:
            raise WorkerError("open_failed", f"The appliance did not start: {exc}") from None
        self.qemu_pid = g.get_pid()
        times["launch"] = round(time.monotonic() - mark, 2)

        self.emit("stage", stage="inspect")
        mark = time.monotonic()
        activation = ""
        try:
            # The appliance takes the server's LVM settings, which leave guest volume groups inactive.
            g.vg_activate_all(True)
        except RuntimeError as exc:
            activation = str(exc).rsplit(": ", 1)[-1]
        if g.feature_available(["ldm"]):
            with contextlib.suppress(RuntimeError):
                g.ldmtool_create_all()
        filesystems = g.list_filesystems()
        self.systems, mapped = self._inspect(g)
        self.volumes = self._discover(g, filesystems, mapped, activation)
        times["inspect"] = round(time.monotonic() - mark, 2)

        self.emit("stage", stage="mount")
        mark = time.monotonic()
        for volume in self.volumes:
            if volume.state == "mountable":
                volume.mount = f"/{volume.id}"
                g.mkmountpoint(volume.mount)
        for volume in self.volumes:
            if volume.state == "mountable":
                self._mount(g, volume)
        times["mount"] = round(time.monotonic() - mark, 2)
        times["ready"] = round(time.monotonic() - started, 2)
        return {"protocol": PROTOCOL, "kvm": self.kvm, "seconds": times, **self.describe()}

    def describe(self) -> dict:
        return {"os": self.systems, "volumes": [volume.public() for volume in self.volumes]}

    def _canonical(self, g: Any, device: str) -> str:
        if device.startswith("btrfsvol:"):
            return device
        with contextlib.suppress(RuntimeError):
            return g.canonical_device_name(device)
        return device

    def _inspect(self, g: Any) -> tuple[list[dict], dict[str, tuple[str, str, str]]]:
        """The operating systems found, and for each device what one of them calls it: its OS, mount point and
        drive letter."""
        systems: list[dict] = []
        mapped: dict[str, tuple[str, str, str]] = {}
        try:
            roots = g.inspect_os()
        except RuntimeError as exc:
            self.emit("log", level="warning", message=f"The guest's operating system was not recognized: {exc}")
            return systems, mapped
        for number, root in enumerate(roots, start=1):
            system_id = f"os{number}"
            info = {"id": system_id}
            for key, call in (
                ("type", g.inspect_get_type),
                ("distro", g.inspect_get_distro),
                ("product", g.inspect_get_product_name),
                ("hostname", g.inspect_get_hostname),
                ("arch", g.inspect_get_arch),
            ):
                with contextlib.suppress(RuntimeError):
                    info[key] = call(root)
            with contextlib.suppress(RuntimeError):
                info["version"] = f"{g.inspect_get_major_version(root)}.{g.inspect_get_minor_version(root)}"
            systems.append(info)
            if info.get("type") == "windows":
                with contextlib.suppress(RuntimeError):
                    for letter, device in g.inspect_get_drive_mappings(root).items():
                        mapped.setdefault(self._canonical(g, device), (system_id, "", letter.upper()))
                continue
            with contextlib.suppress(RuntimeError):
                for mountpoint, device in sorted(g.inspect_get_mountpoints(root).items()):
                    mapped.setdefault(self._canonical(g, device), (system_id, mountpoint, ""))
        return systems, mapped

    def _describe_device(self, g: Any, volume: Volume) -> None:
        device = volume.device
        if device.startswith("btrfsvol:"):
            device = volume.device[len("btrfsvol:"):].rsplit("/" + volume.subvolume, 1)[0]
        with contextlib.suppress(RuntimeError):
            volume.size = int(g.blockdev_getsize64(device))
        with contextlib.suppress(RuntimeError):
            volume.label = g.vfs_label(volume.device)
        with contextlib.suppress(RuntimeError):
            volume.uuid = g.vfs_uuid(volume.device)

    def _discover(
        self, g: Any, filesystems: dict[str, str], mapped: dict[str, tuple[str, str, str]], activation: str
    ) -> list[Volume]:
        volumes: list[Volume] = []
        known: set[str] = set()
        bases = {device: fstype for device, fstype in filesystems.items() if not device.startswith("btrfsvol:")}
        for device, fstype in filesystems.items():
            canonical = self._canonical(g, device)
            known.add(canonical)
            volume = Volume(id="", device=canonical, type=fstype)
            if device.startswith("btrfsvol:"):
                base = next((item for item in bases if device.startswith(f"btrfsvol:{item}/")), "")
                volume.subvolume = device[len(f"btrfsvol:{base}/"):] if base else ""
            if not self._classify(volume):
                continue
            volumes.append(volume)

        # Members that list_filesystems leaves out: arrays that did not assemble and groups that did not activate.
        for array in g.list_md_devices():
            with contextlib.suppress(RuntimeError):
                for member in g.md_stat(array):
                    known.add(self._canonical(g, member["mdstat_device"]))
        physical = {self._canonical(g, device) for device in g.pvs()}
        known |= physical
        for logical in g.lvs():
            canonical = self._canonical(g, logical)
            if canonical in known:
                continue
            try:
                g.vfs_type(canonical)
                continue  # active, with a file system list_filesystems leaves out or with none
            except RuntimeError:
                pass
            reason = "its volume group could not be activated, often because a disk of the group is missing"
            volumes.append(
                Volume(id="", device=canonical, type="lvm", state="incomplete",
                       reason=reason + (f": {activation}" if activation else ""))
            )
            known.add(canonical)
        partitions = g.list_partitions()
        for device in partitions + g.list_devices():
            canonical = self._canonical(g, device)
            if canonical in known or any(part.startswith(device) and part != device for part in partitions):
                continue
            try:
                fstype = g.vfs_type(device)
            except RuntimeError:
                fstype = ""
            volume = Volume(id="", device=canonical, type=fstype or "unknown")
            if fstype.lower() == "linux_raid_member":
                volume.state = "incomplete"
                volume.reason = "a member of an md RAID array that did not assemble, often because a disk is missing"
            elif fstype.lower() == "lvm2_member" and canonical not in physical:
                volume.state = "incomplete"
                volume.reason = "an LVM physical volume that LVM could not read"
            elif not self._classify(volume):
                continue
            volumes.append(volume)

        for volume in volumes:
            self._describe_device(g, volume)
            if volume.type == "unknown" and volume.state == "unreadable" and volume.size < UNKNOWN_LISTED_BYTES:
                volume.state = "skip"
            owner = mapped.get(volume.device)
            if owner:
                volume.os, volume.mountpoint, volume.drive = owner
        volumes = sorted((volume for volume in volumes if volume.state != "skip"), key=view_order)
        for number, volume in enumerate(volumes, start=1):
            volume.id = f"v{number}"
        archive_roots(volumes)
        return volumes

    @staticmethod
    def _classify(volume: Volume) -> bool:
        """Sets the volume's state from its type; False for what is no volume to show."""
        fstype = volume.type.lower()
        if fstype in SKIPPED_TYPES:
            return False
        if fstype in LOCKED_TYPES:
            volume.state = "locked"
            volume.reason = f"{LOCKED_TYPES[fstype]}, which is not opened in this release"
        elif fstype in UNSUPPORTED_TYPES:
            volume.state = "unsupported"
            volume.reason = UNSUPPORTED_TYPES[fstype]
        elif fstype in ("", "unknown"):
            volume.state = "unreadable"
            volume.reason = "no file system that Linux can read: ReFS, Storage Spaces or an unformatted partition"
        else:
            volume.state = "mountable"
        return True

    def _mount(self, g: Any, volume: Volume) -> None:
        if volume.type == "ntfs":
            self._replay_ntfs_log(g, volume)
        # Two points of one VM or a cloned disk carry the same xfs UUID, which xfs refuses without nouuid.
        options = "ro,nouuid" if volume.type == "xfs" else "ro"
        try:
            g.mount_options(options, volume.device, volume.mount)
        except RuntimeError as exc:
            volume.state = "unreadable"
            volume.reason = f"it did not mount: {str(exc).rsplit(': ', 1)[-1]}"
            return
        volume.state = "mounted"
        with contextlib.suppress(RuntimeError):
            vfs = g.statvfs(volume.mount)
            volume.used = (int(vfs["blocks"]) - int(vfs["bfree"])) * int(vfs["frsize"])

    def _replay_ntfs_log(self, g: Any, volume: Volume) -> None:
        """ntfs-3g never replays NTFS's log. A volume that Windows did not close, as in a crash-consistent point, is
        mounted once read-write with the kernel's ntfs3, which replays it into the overlay."""
        try:
            code = g.ntfs_3g_probe(True, volume.device)
        except RuntimeError:
            return
        if code not in (14, 15):
            return
        try:
            g.mount_vfs("rw", "ntfs3", volume.device, volume.mount)
            g.umount(volume.mount)
            volume.notes.append("Windows did not close the volume: its log was replayed into the session's overlay")
        except RuntimeError as exc:
            volume.notes.append(
                f"Windows did not close the volume and its log could not be replayed ({str(exc).rsplit(': ', 1)[-1]}):"
                " the files show what was last written to the disk"
            )

    # Paths

    def volume(self, volume_id: Any) -> Volume:
        found = next((volume for volume in self.volumes if volume.id == volume_id), None)
        if found is None:
            raise WorkerError("unknown_volume", f"The session has no volume {volume_id}")
        if found.state != "mounted":
            raise WorkerError("volume_unreadable", f"Volume {found.id} cannot be read: {found.reason}")
        return found

    def resolve(self, volume: Volume, path: Any, follow_last: bool) -> str:
        """The path inside the volume with the guest's symbolic links resolved as the guest would, with the volume
        as its root; the last part is followed only when follow_last is set."""
        norm = normalize(path)
        if norm == "/":
            return norm
        check = norm if follow_last else posixpath.dirname(norm)
        if check == "/":
            return norm
        try:
            # realpath works in the appliance's root, not the volume's: when it gives another path, the path goes
            # through a link, and the slow way resolves it with the volume as root.
            if self.g.realpath(volume.mount + check) == volume.mount + check:
                return norm
        except RuntimeError:
            pass
        return self._resolve_slowly(volume, norm, follow_last)

    def _resolve_slowly(self, volume: Volume, norm: str, follow_last: bool) -> str:
        pending = [part for part in norm.split("/") if part]
        current: list[str] = []
        hops = 0
        while pending:
            part = pending.pop(0)
            if part == ".":
                continue
            if part == "..":
                if current:
                    current.pop()
                continue
            candidate = current + [part]
            shown = "/" + "/".join(candidate)
            if not pending and not follow_last:
                current = candidate
                break
            try:
                mode = int(self.g.lstatns(volume.mount + shown)["st_mode"])
            except RuntimeError as exc:
                raise guest_error(exc, f"{volume.id}:{shown}") from None
            if stat.S_ISLNK(mode):
                hops += 1
                if hops > LINK_HOPS:
                    raise WorkerError("link_loop", f"{volume.id}:{norm}: too many levels of symbolic links")
                target = volume.guest_link(self.g.readlink(volume.mount + shown))
                if target.startswith("/"):
                    current = []
                pending = [item for item in target.split("/") if item] + pending
                continue
            if pending and not stat.S_ISDIR(mode):
                raise WorkerError("not_a_folder", f"{volume.id}:{shown}: Not a directory")
            current = candidate
        return "/" + "/".join(current)

    def folder(self, message: dict) -> tuple[Volume, str, str]:
        volume = self.volume(message.get("volume"))
        path = self.resolve(volume, message.get("path", "/"), follow_last=True)
        where = volume.mount + ("" if path == "/" else path)
        try:
            st = self.g.lstatns(where)
        except RuntimeError as exc:
            raise guest_error(exc, f"{volume.id}:{path}") from None
        if not stat.S_ISDIR(int(st["st_mode"])):
            raise WorkerError("not_a_folder", f"{volume.id}:{path}: Not a directory")
        return volume, path, where

    def folder_names(self, where: str) -> list[Name]:
        """The names in a folder, sorted, read raw so that a name that is not UTF-8 does not fail the folder."""
        cached = self.names.get(where)
        if cached is not None:
            self.names.move_to_end(where)
            return cached
        target = os.path.join(self.work, "names")
        try:
            self.g.ls0(where, target)
            with open(target, "rb") as handle:
                names = decode_names(handle.read())
        finally:
            with contextlib.suppress(OSError):
                os.unlink(target)
        self.names[where] = names
        while len(self.names) > NAME_CACHE_FOLDERS:
            self.names.popitem(last=False)
        return names

    def entries(self, where: str) -> list[tuple[Name, str]]:
        """The names in a folder with their types, for walks: readdir in one call, or names and their stat."""
        try:
            found = self.g.readdir(where)
            return [(Name(entry["name"]), READDIR_KINDS.get(entry["ftyp"], "unknown"))
                    for entry in found if entry["name"] not in (".", "..")]
        except (UnicodeDecodeError, RuntimeError):
            # A name that is not UTF-8, or a folder too large for one message of the daemon.
            pass
        names = self.folder_names(where)
        readable = [name for name in names if name.readable]
        stats = self.g.lstatnslist(where, [name.text for name in readable]) if readable else []
        kinds = {name.text: kind(int(st["st_mode"])) for name, st in zip(readable, stats) if int(st["st_ino"]) >= 0}
        return [(name, kinds.get(name.text, "unknown") if name.readable else "unknown") for name in names]

    def check_cancel(self) -> None:
        if self.cancelled.is_set():
            raise WorkerError("cancelled", "The command was cancelled")

    # Commands

    def list(self, message: dict) -> dict:
        volume, path, where = self.folder(message)
        limit = bounded(message, "limit", PAGE_LIMIT, PAGE_LIMIT)
        cursor = message.get("cursor")
        try:
            names = self.folder_names(where)
        except (RuntimeError, UnicodeError) as exc:
            raise guest_error(exc, f"{volume.id}:{path}") from None
        keys = [sort_key(name.text) for name in names]
        start = bisect.bisect_right(keys, sort_key(cursor)) if isinstance(cursor, str) and cursor else 0
        page = names[start:start + limit]
        readable = [name.text for name in page if name.readable]
        try:
            stats = dict(zip(readable, self.g.lstatnslist(where, readable))) if readable else {}
            links = [text for text in readable if stat.S_ISLNK(int(stats[text]["st_mode"]))]
            targets = dict(zip(links, map(volume.guest_link, self.g.readlinklist(where, links)))) if links else {}
        except RuntimeError as exc:
            raise guest_error(exc, f"{volume.id}:{path}") from None
        entries = []
        for name in page:
            st = stats.get(name.text)
            if not name.readable or st is None or int(st["st_ino"]) < 0:
                entries.append({"name": name.text, "type": "unknown", "unreadable_name": not name.readable})
                continue
            entries.append(summary(name.text, st, targets.get(name.text)))
        more = start + limit < len(names)
        return {
            "volume": volume.id,
            "path": path,
            "total": len(names),
            "entries": entries,
            "next_cursor": page[-1].text if more and page else None,
        }

    def entry(self, message: dict) -> dict:
        volume = self.volume(message.get("volume"))
        path = self.resolve(volume, message.get("path", "/"), follow_last=False)
        where = volume.mount + ("" if path == "/" else path)
        shown = f"{volume.id}:{path}"
        try:
            st = self.g.lstatns(where)
            link = volume.guest_link(self.g.readlink(where)) if stat.S_ISLNK(int(st["st_mode"])) else None
        except RuntimeError as exc:
            raise guest_error(exc, shown) from None
        details = summary(posixpath.basename(path) or "/", st, link)
        details.update(volume=volume.id, path=path, nlink=int(st["st_nlink"]), inode=int(st["st_ino"]))
        try:
            attributes = self.g.lgetxattrs(where)
        except RuntimeError:
            attributes = []
        xattrs, acl = [], {}
        for attribute in attributes:
            name, value = attribute["attrname"], bytes(attribute["attrval"])
            if name in ("system.posix_acl_access", "system.posix_acl_default"):
                which = name.rsplit("_", 1)[-1]
                with contextlib.suppress(RuntimeError):
                    acl[which] = self.g.acl_get_file(where, which).strip("\n")
                continue
            shown_value = {"name": name, "size": len(value)}
            if len(value) <= 4096:
                shown_value["value"] = base64.b64encode(value).decode()
            xattrs.append(shown_value)
        details["xattrs"] = xattrs
        if acl:
            details["acl"] = acl
        if stat.S_ISDIR(int(st["st_mode"])):
            with contextlib.suppress(RuntimeError, UnicodeError):
                details["entries"] = len(self.folder_names(where))
        return details

    def find(self, message: dict) -> dict:
        volume, path, where = self.folder(message)
        matches_name = name_matcher(message.get("pattern"), bool(message.get("case_sensitive", False)))
        limit = bounded(message, "limit", FIND_RESULTS, FIND_RESULTS_MAX)
        seconds = bounded(message, "seconds", FIND_SECONDS, FIND_SECONDS_MAX)
        started = time.monotonic()
        deadline = started + seconds
        waiting = collections.deque([(where, path)])
        matches: list[dict] = []
        folders = unreadable = 0
        truncated = None
        while waiting:
            self.check_cancel()
            if time.monotonic() > deadline:
                truncated = "time"
                break
            folder, shown = waiting.popleft()
            try:
                found = self.entries(folder)
            except RuntimeError:
                unreadable += 1
                continue
            folders += 1
            hits = []
            for name, entry_kind in sorted(found, key=lambda item: sort_key(item[0].text)):
                if entry_kind == "folder" and name.readable:
                    waiting.append((folder + "/" + name.text, join(shown, name.text)))
                elif not name.readable:
                    unreadable += 1
                if name.readable and matches_name(name.text):
                    hits.append(name.text)
            if hits:
                try:
                    stats = self.g.lstatnslist(folder, hits)
                except RuntimeError:
                    stats = []
                for text, st in zip(hits, stats):
                    if int(st["st_ino"]) >= 0:
                        matches.append({**summary(text, st), "path": join(shown, text)})
            if len(matches) >= limit:
                truncated = "results" if waiting or len(matches) > limit else None
                matches = matches[:limit]
                break
        return {
            "volume": volume.id,
            "path": path,
            "matches": matches,
            "truncated": truncated,
            "folders": folders,
            "unreadable": unreadable,
            "seconds": round(time.monotonic() - started, 2),
        }

    def selection(self, message: dict) -> list[Item]:
        items = message.get("items")
        if not isinstance(items, list) or not items:
            raise bad_request("A selection lists items, each a volume and a path")
        if len(items) > SELECTION_MAX:
            raise bad_request(f"A selection holds at most {SELECTION_MAX} items")
        found = []
        for item in items:
            if not isinstance(item, dict):
                raise bad_request("A selection lists items, each a volume and a path")
            volume = self.volume(item.get("volume"))
            path = self.resolve(volume, item.get("path", "/"), follow_last=False)
            where = volume.mount + ("" if path == "/" else path)
            try:
                found.append(Item(volume=volume, path=path, stat=self.g.lstatns(where)))
            except RuntimeError as exc:
                raise guest_error(exc, f"{volume.id}:{path}") from None
        return without_nested(found)

    def size(self, message: dict) -> dict:
        items = self.selection(message)
        seconds = bounded(message, "seconds", SIZE_SECONDS, SIZE_SECONDS_MAX)
        started = time.monotonic()
        deadline = started + seconds
        files = folders = links = others = unreadable = 0
        data = 0
        complete = True
        for item in items:
            mode = int(item.stat["st_mode"])
            if stat.S_ISREG(mode):
                files += 1
                data += int(item.stat["st_size"])
                continue
            if stat.S_ISLNK(mode):
                links += 1
                continue
            if not stat.S_ISDIR(mode):
                others += 1
                continue
            waiting = collections.deque([item.mount_path])
            while waiting:
                self.check_cancel()
                if time.monotonic() > deadline:
                    complete = False
                    break
                folder = waiting.popleft()
                folders += 1
                try:
                    found = self.entries(folder)
                except RuntimeError:
                    unreadable += 1
                    continue
                regular = []
                for name, entry_kind in found:
                    if not name.readable:
                        unreadable += 1
                    elif entry_kind == "folder":
                        waiting.append(folder + "/" + name.text)
                    elif entry_kind == "file":
                        regular.append(name.text)
                    elif entry_kind == "link":
                        links += 1
                    else:
                        others += 1
                if regular:
                    files += len(regular)
                    with contextlib.suppress(RuntimeError):
                        data += sum(max(0, int(st["st_size"])) for st in self.g.lstatnslist(folder, regular))
            if not complete:
                break
        return {
            "files": files,
            "folders": folders,
            "links": links,
            "others": others,
            "bytes": data,
            "unreadable": unreadable,
            "complete": complete,
            "seconds": round(time.monotonic() - started, 2),
        }

    @contextlib.contextmanager
    def transfer(self, call: Callable[[str], None]) -> Iterator[tuple[Any, list[BaseException]]]:
        """A pipe that a libguestfs transfer writes to in a thread of its own, read here as a file. A failure of the
        call is in the list once the block ends."""
        reader, writer = os.pipe()
        failure: list[BaseException] = []

        def produce() -> None:
            try:
                call(f"/dev/fd/{writer}")
            except BaseException as exc:  # noqa: BLE001 - reported to the reader
                failure.append(exc)
            finally:
                os.close(writer)

        thread = threading.Thread(target=produce, name="flr-transfer", daemon=True)
        thread.start()
        pipe = os.fdopen(reader, "rb", buffering=READ_BLOCK)
        try:
            yield pipe, failure
            # What the reader left, such as a tar stream's last padding: closing early would fail the call.
            while pipe.read(READ_BLOCK):
                pass
        except BaseException:
            self.g.user_cancel()
            raise
        finally:
            pipe.close()
            thread.join()

    def member(self, volume: Volume, where: str, name: str, st: dict) -> tarfile.TarInfo:
        """A tar member for one entry that is not a folder, with what GNU tar would record for it."""
        mode = int(st["st_mode"])
        info = tarfile.TarInfo(name)
        info.mode = mode & 0o7777
        info.uid, info.gid = int(st["st_uid"]), int(st["st_gid"])
        info.mtime = int(st["st_mtime_sec"])
        info.pax_headers["mtime"] = f"{int(st['st_mtime_sec'])}.{int(st['st_mtime_nsec']):09d}"
        if stat.S_ISREG(mode):
            info.type, info.size = tarfile.REGTYPE, int(st["st_size"])
        elif stat.S_ISLNK(mode):
            info.type, info.linkname = tarfile.SYMTYPE, volume.guest_link(self.g.readlink(where))
        elif stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
            info.type = tarfile.CHRTYPE if stat.S_ISCHR(mode) else tarfile.BLKTYPE
            info.devmajor, info.devminor = os.major(int(st["st_rdev"])), os.minor(int(st["st_rdev"]))
        elif stat.S_ISFIFO(mode):
            info.type = tarfile.FIFOTYPE
        else:
            raise WorkerError("not_supported", f"{name}: a socket, which an archive cannot hold")
        try:
            attributes = self.g.lgetxattrs(where)
        except RuntimeError:
            attributes = []
        for attribute in attributes:
            attribute_name, value = attribute["attrname"], bytes(attribute["attrval"])
            info.pax_headers[f"SCHILY.xattr.{attribute_name}"] = value.decode("utf-8", "surrogateescape")
            if attribute_name == "security.selinux":
                info.pax_headers["RHT.security.selinux"] = value.rstrip(b"\0").decode("utf-8", "surrogateescape")
            if attribute_name == "system.posix_acl_access":
                with contextlib.suppress(RuntimeError):
                    info.pax_headers["SCHILY.acl.access"] = self.g.acl_get_file(where, "access").strip("\n")
        return info

    def add_single(self, writer: Any, tally: ArchiveTally, volume: Volume, where: str, name: str, st: dict) -> None:
        try:
            info = self.member(volume, where, name, st)
        except WorkerError as exc:
            tally.skip(name, exc.message.split(": ", 1)[-1])
            return
        except RuntimeError as exc:
            tally.error(name, str(guest_error(exc, name)))
            return
        if not info.isreg():
            reason = writer.add(info, None)
            if reason:
                tally.skip(name, reason)
            else:
                tally.count(info)
            return
        with self.transfer(lambda target: self.g.download(where, target)) as (pipe, failure):
            reason = writer.add(info, pipe)
        if failure:
            raise guest_error(failure[0], name)
        if reason:
            tally.skip(name, reason)
        else:
            tally.count(info)

    def add_tree(self, writer: Any, tally: ArchiveTally, item: Item) -> None:
        """A selected folder: libguestfs's tar_out streams it, and its members go to the archive under the
        folder's name there."""
        prefix = item.archive_name
        hard_links: list[tuple[str, str]] = []
        with self.transfer(
            lambda target: self.g.tar_out(
                item.mount_path, target, numericowner=True, xattrs=True, selinux=True, acls=True
            )
        ) as (pipe, failure):
            try:
                stream = tarfile.open(fileobj=pipe, mode="r|", encoding="utf-8", errors="surrogateescape")
            except tarfile.ReadError:
                stream = None
            while stream is not None:
                info = stream.next()
                if info is None:
                    break
                # tarfile keeps every member it read, which a large tree would fill memory with.
                stream.members.clear()
                self.check_cancel()
                original_link = info.linkname
                moved = renamed(info, prefix)
                if moved is None:
                    continue
                if moved.issym():
                    moved.linkname = item.volume.guest_link(moved.linkname)
                reason = writer.add(moved, stream.extractfile(moved) if moved.isreg() else None)
                if reason == "hardlink":
                    relative = original_link[2:] if original_link.startswith("./") else original_link
                    hard_links.append((moved.name, item.mount_path + "/" + relative))
                elif reason:
                    tally.skip(moved.name, reason)
                else:
                    tally.count(moved)
        if failure:
            text = str(failure[0])
            unread = tar_errors(text)
            if not unread:
                raise guest_error(failure[0], prefix or "/")
            for relative, why in unread:
                tally.error(join(prefix, relative), why)
        # zip has no hard links: each one takes its target's data again, now that the handle is free.
        for name, where in hard_links:
            self.check_cancel()
            try:
                st = self.g.lstatns(where)
            except RuntimeError as exc:
                tally.error(name, str(guest_error(exc, name)))
                continue
            self.add_single(writer, tally, item.volume, where, name, st)

    def archive(self, message: dict, fd: int | None) -> dict:
        if fd is None:
            raise bad_request("An archive needs the pipe to write to, passed with the command")
        output: Output | None = None
        try:
            archive_format = message.get("format")
            if archive_format not in (TarWriter.format, ZipWriter.format):
                raise bad_request("An archive is tar.gz or zip")
            compression = message.get("compression", "deflate")
            if compression not in ("deflate", "store"):
                raise bad_request("A zip's compression is deflate or store")
            items = self.selection(message)
            started = time.monotonic()
            running = self.running
            output = Output(
                fd, self.cancelled,
                lambda written: self.emit("progress", id=running.id if running else None, written=written),
            )
            if running:
                running.output = output
            writer: Any = (
                TarWriter(output, items) if archive_format == TarWriter.format
                else ZipWriter(output, compression)
            )
            tally = ArchiveTally()
            for item in sorted(items, key=lambda entry: len(entry.volume.archive_root)):
                self.check_cancel()
                writer.begin(item)
                if item.is_folder:
                    self.add_tree(writer, tally, item)
                else:
                    self.add_single(writer, tally, item.volume, item.mount_path, item.archive_name, item.stat)
            writer.close()
        finally:
            if output is not None:
                output.close()
            else:
                os.close(fd)
        return {
            "format": archive_format,
            "files": tally.files,
            "folders": tally.folders,
            "links": tally.links,
            "data_bytes": tally.data_bytes,
            "archive_bytes": output.written,
            "skipped": tally.skipped,
            "skipped_count": tally.skipped_count,
            "errors": tally.errors,
            "error_count": tally.error_count,
            "seconds": round(time.monotonic() - started, 2),
        }


# ---- the worker --------------------------------------------------------------------------------------------------


class Worker:
    """The command loop: the main thread reads commands, an engine thread runs them on the session one at a time,
    and a watchdog holds them to their time limits.

    The worker of a restore to another platform runs the same loop on a session and commands of its own."""

    session_type: type[Appliance] = Session
    commands_taken = frozenset({"open", "volumes", "list", "entry", "find", "size", "archive"})

    def __init__(self, channel: Channel, parent: int = 0, exit: Callable[[int], Any] = os._exit) -> None:
        self.channel = channel
        self.parent = parent
        self.exit = exit
        self.close_timer: threading.Timer | None = None
        self.session = self.session_type(self.event)
        self.commands: queue.Queue = queue.Queue()
        self.opened = False
        self.closing = False
        self.aborted = False
        self.lock = threading.Lock()
        self.cancel_reason: str | None = None
        self.engine = threading.Thread(target=self.run_engine, name="flr-engine", daemon=True)
        self.watchdog = threading.Thread(target=self.run_watchdog, name="flr-watchdog", daemon=True)

    def event(self, name: str, **fields: Any) -> None:
        self.channel.send({"event": name, **fields})

    def answer(self, command_id: Any, result: dict | None = None, error: WorkerError | None = None) -> None:
        if error is None:
            self.channel.send({"id": command_id, "ok": True, "result": result or {}})
        else:
            self.channel.send({"id": command_id, "ok": False, "error": {"code": error.code, "message": error.message}})

    # Main thread

    def serve(self) -> None:
        self.engine.start()
        self.watchdog.start()
        for message in self.channel.receive():
            self.dispatch(message)
        self.request_close("abr-core closed the channel")
        self.engine.join(CLOSE_SECONDS + GRACE_SECONDS)

    def dispatch(self, message: dict) -> None:
        command_id, cmd = message.get("id"), message.get("cmd")
        if cmd == "cancel":
            self.cancel("cancelled")
            self.answer(command_id, {"cancelled": self.session.running is not None})
            return
        if cmd == "close":
            self.request_close("closed", command_id)
            return
        fd = self.channel.take_fd() if cmd == "archive" else None
        if self.closing:
            error = WorkerError("closed", "The session is closing")
        elif cmd not in self.commands_taken:
            error = WorkerError("unknown_command", f"Unknown command {cmd!r}")
        else:
            error = self.refusal(cmd)
        if error is not None:
            if fd is not None:
                os.close(fd)
            self.answer(command_id, error=error)
            return
        if cmd == "open":
            self.opened = True
        self.commands.put((message, fd))

    def refusal(self, cmd: str) -> WorkerError | None:
        """Why the session cannot take a command now."""
        if cmd == "open" and self.opened:
            return WorkerError("bad_request", "The session is open already")
        if cmd != "open" and not self.opened:
            return WorkerError("not_open", "The first command is open")
        if self.session.running is not None and self.session.running.cmd == "archive":
            return WorkerError("busy", "An archive is being written in this session; wait for it or cancel it")
        return None

    def cancel(self, reason: str) -> None:
        running = self.session.running
        if running is None:
            return
        self.cancel_reason = reason
        running.cancelled_at = running.cancelled_at or time.monotonic()
        self.session.cancelled.set()
        if self.session.g is not None:
            with contextlib.suppress(Exception):
                self.session.g.user_cancel()

    def request_close(self, reason: str, command_id: Any = None) -> None:
        with self.lock:
            if self.closing:
                if command_id is not None:
                    self.answer(command_id, {"closed": True})
                return
            self.closing = True
        self.cancel("closed")
        self.close_timer = threading.Timer(
            CLOSE_SECONDS, self.abort, args=("closed", f"The session did not close within {CLOSE_SECONDS} s")
        )
        self.close_timer.daemon = True
        self.close_timer.start()
        self.commands.put(({"id": command_id, "cmd": "close", "reason": reason}, None))

    # Engine thread

    def run_engine(self) -> None:
        while True:
            message, fd = self.commands.get()
            cmd, command_id = message.get("cmd"), message.get("id")
            if cmd == "close":
                self.session.shutdown()
                if self.close_timer is not None:
                    self.close_timer.cancel()
                if command_id is not None:
                    self.answer(command_id, {"closed": True})
                with contextlib.suppress(OSError):
                    self.channel.sock.shutdown(socket.SHUT_RDWR)
                return
            if self.closing:
                if fd is not None:
                    os.close(fd)
                self.answer(command_id, error=WorkerError("closed", "The session is closing"))
                continue
            self.session.cancelled.clear()
            self.cancel_reason = None
            self.session.running = Running(command_id, cmd, time.monotonic(), self.limit(cmd, message))
            try:
                if cmd == "archive":
                    result = self.session.archive(message, fd)
                elif cmd == "volumes":
                    result = self.session.describe()
                else:
                    result = getattr(self.session, cmd)(message)
                self.answer(command_id, result)
            except Exception as exc:  # noqa: BLE001 - one command fails, not the session
                self.fail(command_id, cmd, self.failure(cmd, exc))
            finally:
                self.session.running = None

    def failure(self, cmd: str, exc: Exception) -> WorkerError:
        """What a failed command answers. Once a command is cancelled, whatever it fails with, such as a transfer
        that libguestfs cut short, is the cancel."""
        if self.session.cancelled.is_set():
            if self.cancel_reason in ("timeout", "stalled"):
                return WorkerError(self.cancel_reason, f"The {cmd} command ran past its time limit and was stopped")
            if not isinstance(exc, WorkerError) or exc.code not in ("cancelled", "broken_pipe"):
                return WorkerError("cancelled", f"The {cmd} command was cancelled")
        if isinstance(exc, WorkerError):
            return exc
        traceback.print_exc()
        return guest_error(exc, f"The {cmd} command")

    def fail(self, command_id: Any, cmd: str, error: WorkerError) -> None:
        self.answer(command_id, error=error)
        if cmd == "open":
            # A session that did not open has nothing to serve: it ends, and its nbdkits and folder go with it.
            self.request_close("open failed")

    @staticmethod
    def limit(cmd: str, message: dict) -> float:
        def given(key: str, default: int, maximum: int) -> int:
            value = message.get(key)
            usable = isinstance(value, int) and not isinstance(value, bool) and value > 0
            return min(value, maximum) if usable else default

        if cmd == "open":
            return float(given("open_seconds", OPEN_SECONDS, 3600))
        if cmd == "find":
            return given("seconds", FIND_SECONDS, FIND_SECONDS_MAX) + GRACE_SECONDS
        if cmd == "size":
            return given("seconds", SIZE_SECONDS, SIZE_SECONDS_MAX) + GRACE_SECONDS
        if cmd == "archive":
            return float(ARCHIVE_STALL_SECONDS)
        return float(COMMAND_SECONDS.get(cmd, 60))

    # Watchdog thread

    def run_watchdog(self) -> None:
        while not self.aborted and not (self.closing and not self.engine.is_alive()):
            time.sleep(1)
            if self.parent and os.getppid() != self.parent:
                self.request_close("abr-core is gone")
            running = self.session.running
            if running is None:
                continue
            now = time.monotonic()
            if running.cancelled_at is None:
                since = running.output.progress_at if running.output else running.started
                if now - since > running.limit:
                    self.cancel("stalled" if running.cmd == "archive" else "timeout")
            elif now - running.cancelled_at > GRACE_SECONDS:
                self.abort(
                    "timeout", f"The {running.cmd} command did not stop when cancelled; the session ends", running.id
                )

    def abort(self, code: str, message: str, command_id: Any = None) -> None:
        """Ends the session at once, when the libguestfs handle no longer answers."""
        with self.lock:
            if self.aborted:
                return
            self.aborted = True
        if command_id is not None:
            self.answer(command_id, error=WorkerError(code, message))
        self.event("ended", code=code, message=message)
        self.session.kill()
        self.exit(2)


def main(worker_type: type[Worker] = Worker, name: str = "FLR worker") -> None:
    parser = argparse.ArgumentParser(description=f"The {name} of abr-core; abr-core starts it, not a user.")
    parser.add_argument("--fd", type=int, required=True, help="the worker's end of the socket pair")
    parser.add_argument("--parent", type=int, default=0, help="abr-core's process, to end when it is gone")
    args = parser.parse_args()
    os.umask(0o077)
    sock = socket.socket(fileno=args.fd)
    worker = worker_type(Channel(sock), args.parent)

    def stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=worker.request_close, args=("signal",), daemon=True).start()

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, stop)
    worker.serve()
    sys.exit(0)


if __name__ == "__main__":
    main()
