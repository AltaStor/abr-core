# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Files of a Windows guest: paths in the letters it has for them, and who may change what the worker writes.

ntfs-3g gives every new file full access for everyone. The worker writes drivers and a service, and a user of the guest
who could change one would own the system. So each new file and folder gets its rights here.
"""

from __future__ import annotations

import posixpath
import re
import shlex
import struct
from typing import Any

from python.srv.flr.worker import WorkerError

FULL, READ = 0x1F01FF, 0x1200A9
SYSTEM = (5, 18)
ADMINISTRATORS = (5, 32, 544)
USERS = (5, 32, 545)
# The rights of Windows' own drivers and of a folder that only administrators and the system may open
PUBLIC = ((SYSTEM, FULL), (ADMINISTRATORS, FULL), (USERS, READ))
PRIVATE = ((SYSTEM, FULL), (ADMINISTRATORS, FULL))
OWNER_PRESENT_AND_PROTECTED = 0x9004
INHERITED_BY_ALL = 0x03


def guest_path(g: Any, path: str) -> str:
    """The path in the letters the guest has for the folders and files that exist."""
    known = ""
    for part in path.strip("/").split("/"):
        try:
            known = g.case_sensitive_path(f"{known}/{part}")
        except RuntimeError:
            known = f"{known}/{part}"
    return known


def _sid(parts: tuple[int, ...]) -> bytes:
    authority, *rest = parts
    return struct.pack(">BBHI", 1, len(rest), 0, authority) + struct.pack(f"<{len(rest)}I", *rest)


def descriptor(rights: tuple[tuple[tuple[int, ...], int], ...], *, folder: bool) -> bytes:
    """A security descriptor owned by the administrators, with these rights and none from the folder above."""
    owner, group = _sid(ADMINISTRATORS), _sid(SYSTEM)
    allowed = b""
    for who, access in rights:
        sid = _sid(who)
        allowed += struct.pack("<BBHI", 0, INHERITED_BY_ALL if folder else 0, 8 + len(sid), access) + sid
    acl = struct.pack("<BBHHH", 2, 0, 8 + len(allowed), len(rights), 0) + allowed
    owner_at = 20
    group_at = owner_at + len(owner)
    acl_at = group_at + len(group)
    header = struct.pack("<BBHIIII", 1, 0, OWNER_PRESENT_AND_PROTECTED, owner_at, group_at, 0, acl_at)
    return header + owner + group + acl


def protect(g: Any, paths: list[str], rights: tuple, *, folder: bool = False) -> None:
    """Gives these files or folders the rights, and checks that they have them.

    libguestfs takes no binary value for an extended attribute, so setfattr sets it, in the appliance and not with a
    program of the guest.
    """
    value = descriptor(rights, folder=folder)
    names = " ".join(shlex.quote(f"/sysroot{path}") for path in paths)
    g.debug("sh", [f"setfattr -h -n system.ntfs_acl -v 0x{value.hex()} -- {names}"])
    for path in paths:
        if bytes(g.lgetxattr(path, "system.ntfs_acl"))[20:] != value[20:]:
            raise WorkerError("step_failed", f"{path} did not get its access rights")


def write_driver(g: Any, local: str, path: str) -> None:
    """Puts a driver where Windows has its own ones, with the rights of those."""
    g.upload(local, path)
    protect(g, [path], PUBLIC)


def make_private_folder(g: Any, path: str) -> None:
    """A folder for administrators and the system. Any user of the guest may have made something of this name before,
    so an existing folder gets the same rights, and a link or a file makes way for a folder."""
    if g.is_symlink(path) or (g.exists(path) and not g.is_dir(path)):
        g.rm_rf(path)
    if not g.exists(path):
        g.mkdir(path)
    protect(g, [path], PRIVATE, folder=True)


def put_private(g: Any, folder: str, files: dict[str, str | bytes]) -> None:
    """Writes files below a private folder, each from a local path or its content. Names can have folders."""
    folders = {posixpath.dirname(f"{folder}/{name}") for name in files} - {folder}
    for path in sorted(folders):
        g.mkdir_p(path)
    above = {posixpath.dirname(path) for path in folders} - {folder}
    made = sorted(path for path in folders | above if path.startswith(f"{folder}/"))
    if made:
        protect(g, made, PRIVATE, folder=True)
    for name, source in files.items():
        if isinstance(source, bytes):
            g.write(f"{folder}/{name}", source)
        else:
            g.upload(source, f"{folder}/{name}")
    protect(g, [f"{folder}/{name}" for name in files], PRIVATE)


def company(g: Any, path: str, largest: int = 64 << 20) -> str:
    """The company in the version of a program or a driver, or an empty text."""
    if g.filesize(path) > largest:
        return ""
    content = g.read_file(path)
    label = "CompanyName\0".encode("utf-16-le")
    at = content.rfind(label)
    if at < 0:
        return ""
    # The text starts at the next multiple of 4 bytes, and zeros fill the gap.
    text = content[at + len(label) : at + len(label) + 512]
    return text.decode("utf-16-le", "replace").lstrip("\0").partition("\0")[0].strip()


_PROGRAM = re.compile(r"(?i)(.+?\.(?:exe|sys|dll))(?:\s|$)")
_SYSTEM_ROOT = re.compile(r"(?i)^(\\?systemroot|%systemroot%|%windir%)\\")


def program_path(image: str, service: str, drive: str) -> str:
    """The file that a service runs, from the ImagePath of its key, as a path on the system volume. It is empty for a
    file on another volume. A driver without an ImagePath has the name of its service."""
    if not image.strip():
        return f"/Windows/System32/drivers/{service}.sys"
    path = image.strip()
    if path.startswith('"'):
        path = path[1:].partition('"')[0]
    else:
        program = _PROGRAM.match(path)
        path = program.group(1) if program else path
    path = _SYSTEM_ROOT.sub(lambda _found: "\\Windows\\", path.removeprefix("\\??\\"))
    if path[1:2] == ":":
        if path[0].upper() != drive.upper():
            return ""
        path = path[2:]
    elif not path.startswith("\\"):
        path = f"\\Windows\\{path}"
    return path.replace("\\", "/")
