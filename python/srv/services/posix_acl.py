# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""POSIX ACLs on a local repository this server shares in protected mode.

Samba serves a protected share as the share account itself, without force user, and makes this server's account the
owner of what the share account writes (inherit owner = unix only).
This server's account therefore owns every folder and file and sets the ACLs itself: the share account gets Read &
execute on the repository, Modify on a session while it is open, and Read again once the session is locked.
The ACLs are read and written as the kernel keeps them, in the extended attributes system.posix_acl_access and
system.posix_acl_default, so no ACL tools are needed.
"""

from __future__ import annotations

import errno
import os
import pwd
import secrets
import shutil
import stat
import struct
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

ACCESS = "system.posix_acl_access"
DEFAULT = "system.posix_acl_default"
VERSION = 2
USER_OBJ, USER, GROUP_OBJ, GROUP, MASK, OTHER = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20
NO_ID = 0xFFFFFFFF
LOST_AND_FOUND = "lost+found"
READ, WRITE, EXECUTE = 4, 2, 1
RWX, RX, R, X = 7, 5, 4, 1
OPEN_MODE = 0o2770
# The kernel's form: a version, then per entry its tag, permissions and user or group id, little-endian.
HEADER = struct.Struct("<I")
ENTRY = struct.Struct("<HHI")
TAG_TEXT = {USER_OBJ: "u:", USER: "u:", GROUP_OBJ: "g:", GROUP: "g:", MASK: "m:", OTHER: "o:"}


class PosixAclError(Exception):
    """An ACL could not be read or written, or does not say what it must; the message names the item and why."""


class ProbeFailed(PosixAclError):
    """A protected share did not meet an expectation of its check; the message says which and how to fix it."""


@dataclass(frozen=True, order=True)
class Entry:
    tag: int
    id: int
    perm: int


@dataclass(frozen=True)
class Acl:
    entries: tuple[Entry, ...]

    @classmethod
    def parse(cls, blob: bytes) -> "Acl":
        if len(blob) < HEADER.size or (len(blob) - HEADER.size) % ENTRY.size or HEADER.unpack_from(blob)[0] != VERSION:
            raise PosixAclError("an ACL in a form this server does not read")
        entries = []
        for offset in range(HEADER.size, len(blob), ENTRY.size):
            tag, perm, ident = ENTRY.unpack_from(blob, offset)
            entries.append(Entry(tag, ident, perm))
        return cls(tuple(sorted(entries)))

    @classmethod
    def of_mode(cls, mode: int) -> "Acl":
        """The ACL a file without one has: its owner, group and other permissions."""
        owner, group, other = mode >> 6 & 7, mode >> 3 & 7, mode & 7
        return cls((Entry(USER_OBJ, NO_ID, owner), Entry(GROUP_OBJ, NO_ID, group), Entry(OTHER, NO_ID, other)))

    def blob(self) -> bytes:
        return HEADER.pack(VERSION) + b"".join(ENTRY.pack(entry.tag, entry.perm, entry.id) for entry in self.entries)

    def get(self, tag: int, ident: int = NO_ID) -> Entry | None:
        return next((entry for entry in self.entries if entry.tag == tag and entry.id == ident), None)

    def named(self) -> list[Entry]:
        return [entry for entry in self.entries if entry.tag in (USER, GROUP)]

    def setting(self, tag: int, perm: int, ident: int = NO_ID) -> "Acl":
        kept = [entry for entry in self.entries if (entry.tag, entry.id) != (tag, ident)]
        return Acl(tuple(sorted([*kept, Entry(tag, ident, perm)])))

    def without(self, tag: int, ident: int = NO_ID) -> "Acl":
        return Acl(tuple(entry for entry in self.entries if (entry.tag, entry.id) != (tag, ident)))

    def group_class(self) -> int:
        """The permissions the group class holds, which is the mask setfacl would compute."""
        perm = 0
        for entry in self.entries:
            if entry.tag in (USER, GROUP_OBJ, GROUP):
                perm |= entry.perm
        return perm

    def rights_of(self, uid: int) -> int:
        """What a user who is neither the owner nor in the group gets: its own entry within the mask, or other."""
        entry = self.get(USER, uid)
        if entry is None:
            other = self.get(OTHER)
            return other.perm if other else 0
        mask = self.get(MASK)
        return entry.perm & (mask.perm if mask else RWX)

    def text(self) -> str:
        def perm(value: int) -> str:
            letters = (("r", READ), ("w", WRITE), ("x", EXECUTE))
            return "".join(letter if value & bit else "-" for letter, bit in letters)

        return ",".join(
            f"{TAG_TEXT[entry.tag]}{'' if entry.id == NO_ID else entry.id}:{perm(entry.perm)}" for entry in self.entries
        )


def account_id(account: str) -> int:
    try:
        return pwd.getpwnam(account).pw_uid
    except KeyError:
        raise PosixAclError(f"there is no system account {account} on this server") from None


def _user_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid {uid}"


def _failure(exc: OSError, path: Path, what: str) -> PosixAclError:
    if exc.errno in (errno.EOPNOTSUPP, errno.ENOTSUP):
        return PosixAclError(
            f"the file system of {path} does not keep POSIX ACLs (ext4 and XFS do, ZFS with acltype=posixacl), so "
            "its sessions cannot be locked"
        )
    if exc.errno == errno.EPERM:
        try:
            owner = _user_name(os.lstat(path).st_uid)
        except OSError:
            owner = "another account"
        return PosixAclError(
            f"cannot {what} {path}: it belongs to {owner}, not to {_user_name(os.geteuid())}, which must own every "
            f"folder and file of the repository (chown -R {_user_name(os.geteuid())} gives them back)"
        )
    return PosixAclError(f"cannot {what} {path}: {exc.strerror or exc}")


def _read(path: Path, name: str) -> Acl | None:
    try:
        return Acl.parse(os.getxattr(path, name, follow_symlinks=False))
    except OSError as exc:
        if exc.errno == errno.ENODATA:
            return None
        raise _failure(exc, path, "read the ACL of") from exc


def access_acl(path: Path) -> Acl:
    found = _read(path, ACCESS)
    if found is not None:
        return found
    try:
        return Acl.of_mode(os.lstat(path).st_mode)
    except OSError as exc:
        raise _failure(exc, path, "read the ACL of") from exc


def default_acl(path: Path) -> Acl | None:
    return _read(path, DEFAULT)


def _write(path: Path, name: str, acl: Acl | None) -> None:
    try:
        if acl is None:
            try:
                os.removexattr(path, name, follow_symlinks=False)
            except OSError as exc:
                if exc.errno != errno.ENODATA:
                    raise
        else:
            os.setxattr(path, name, acl.blob(), follow_symlinks=False)
    except OSError as exc:
        raise _failure(exc, path, "change the ACL of") from exc


def _items(top: Path) -> list[tuple[Path, bool]]:
    """A folder and everything below it as (path, is a folder), parents first; symbolic links are left out, and so is
    the lost+found of a file system whose root the folder is when it belongs to another account and cannot be opened,
    as the listing of the repository leaves it out."""
    found = [(top, True)]
    for folder, folders, files in os.walk(top, followlinks=False):
        base = Path(folder)
        folders.sort()
        if base == Path(top) and LOST_AND_FOUND in folders and _file_system_folder(base / LOST_AND_FOUND):
            folders.remove(LOST_AND_FOUND)
        for name in [*folders, *sorted(files)]:
            item = base / name
            try:
                mode = os.lstat(item).st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISLNK(mode):
                found.append((item, stat.S_ISDIR(mode)))
    return found


def _file_system_folder(path: Path) -> bool:
    try:
        status = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(status.st_mode) or status.st_uid == os.geteuid() or os.access(path, os.R_OK | os.X_OK):
        return False
    return os.path.ismount(path.parent)


def _limited(acl: Acl, uid: int, perm: int) -> Acl:
    return acl.setting(USER, perm, uid).setting(MASK, perm).setting(OTHER, 0)


def _default_of(item: Path, access: Acl) -> Acl:
    """A folder's default ACL, or the one setfacl would start it from: the owner, group and other of its access ACL."""
    base = tuple(entry for entry in access.entries if entry.tag in (USER_OBJ, GROUP_OBJ, OTHER))
    return default_acl(item) or Acl(base)


def _set_read(item: Path, folder: bool, uid: int, *, setgid: bool = False) -> bool:
    changed = False
    access = access_acl(item)
    limited = _limited(access, uid, RX if folder else R)
    if limited != access:
        _write(item, ACCESS, limited)
        changed = True
    if folder:
        default = _default_of(item, access)
        limited_default = _limited(default, uid, RX)
        if limited_default != default_acl(item):
            _write(item, DEFAULT, limited_default)
            changed = True
        if setgid:
            changed |= _set_group_id(item)
    return changed


def _set_group_id(folder: Path) -> bool:
    try:
        mode = stat.S_IMODE(os.lstat(folder).st_mode)
        if mode & stat.S_ISGID:
            return False
        os.chmod(folder, mode | stat.S_ISGID)
    except OSError as exc:
        raise _failure(exc, folder, "change the mode of") from exc
    return True


# ---- sessions --------------------------------------------------------------------------------------------------------


def open_session(session: Path, share_account: str) -> None:
    """Let the share account write into a session folder this server just made, and into what it makes there.

    The folder becomes setgid 2770, so what Samba writes takes the folder's group, and its default ACL gives the share
    account and this server's account rwx on everything made in it and the group and others nothing."""
    uid, own = account_id(share_account), os.geteuid()
    access = access_acl(session).setting(USER, RWX, uid)
    _write(session, ACCESS, access.setting(MASK, access.group_class()))
    owner = access.get(USER_OBJ)
    default = Acl(
        tuple(
            sorted(
                {
                    Entry(USER_OBJ, NO_ID, owner.perm if owner else RWX),
                    Entry(USER, own, RWX),
                    Entry(USER, uid, RWX),
                    Entry(GROUP_OBJ, NO_ID, 0),
                    Entry(MASK, NO_ID, RWX),
                    Entry(OTHER, NO_ID, 0),
                }
            )
        )
    )
    _write(session, DEFAULT, default)
    try:
        os.chmod(session, OPEN_MODE)
    except OSError as exc:
        raise _failure(exc, session, "change the mode of") from exc


def close_session(session: Path, share_account: str) -> bool:
    return _set_read(session, True, account_id(share_account), setgid=True)


def is_open(session: Path, share_account: str) -> bool:
    """Whether a session folder lets the share account write into it."""
    return bool(access_acl(session).rights_of(account_id(share_account)) & WRITE)


@dataclass
class LockReport:
    items: int
    changed: int
    seconds: float


def lock_problems(items: Iterable[tuple[Path, bool]], uid: int) -> list[str]:
    """What still lets the share account change the given items, or makes this server's tools refuse them."""
    own = os.geteuid()
    problems = []
    for item, folder in items:
        try:
            status = os.lstat(item)
        except OSError as exc:
            problems.append(f"{item}: {exc.strerror or exc}")
            continue
        access = access_acl(item)
        if access.rights_of(uid) & WRITE:
            problems.append(f"{item}: the share account may still write ({access.text()})")
        default = default_acl(item) if folder else None
        if default is not None and default.rights_of(uid) & WRITE:
            problems.append(f"{item}: what is made in it would let the share account write ({default.text()})")
        if status.st_uid != own:
            problems.append(f"{item}: it belongs to {_user_name(status.st_uid)}, not to {_user_name(own)}")
        if stat.S_IMODE(status.st_mode) & 0o027:
            problems.append(f"{item}: its mode {stat.S_IMODE(status.st_mode):04o} lets the group write or others in")
    return problems


def lock_session(session: Path, share_account: str) -> LockReport:
    """Take every right to change a session away from the share account, keeping Read, and read everything back.

    Folders end up 2750 and files 0640, as this server's tools want them; an item that does not belong to this server's
    account cannot be locked, and fails the lock by name."""
    started = time.monotonic()
    uid = account_id(share_account)
    items = _items(session)
    changed = 0
    for item, folder in items:
        changed += _set_read(item, folder, uid, setgid=True)
    problems = lock_problems(items, uid)
    if problems:
        shown = "; ".join(problems[:3]) + (f"; and {len(problems) - 3} more" if len(problems) > 3 else "")
        raise PosixAclError(f"The session is not locked: {shown}")
    return LockReport(len(items), changed, time.monotonic() - started)


# ---- a repository's folder -------------------------------------------------------------------------------------------


def check_support(root: Path) -> None:
    """Refuse a folder whose file system does not keep POSIX ACLs, by writing one on a scratch folder in it."""
    scratch = Path(tempfile.mkdtemp(prefix=".abr-acl-check-", dir=root))
    try:
        access = access_acl(scratch)
        _write(scratch, ACCESS, _limited(access, os.geteuid(), RX))
        _write(scratch, DEFAULT, _limited(_default_of(scratch, access), os.geteuid(), RX))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def protect_tree(root: Path, share_account: str) -> int:
    """Give the share account Read on a repository's folder and everything in it, which locks every session there,
    and Read & execute on what is made there later. Returns how many items changed."""
    uid = account_id(share_account)
    return sum(_set_read(item, folder, uid) for item, folder in _items(root))


def release_tree(root: Path, share_account: str) -> int:
    """Take the share account's entries off a repository's folder and everything in it, and leave folders no wider
    than 0750 and files than 0640, as they were before the share was protected. Returns how many items changed."""
    uid = account_id(share_account)
    changed = 0
    for item, folder in _items(root):
        changed += _release(item, folder, uid)
    return changed


def _release(item: Path, folder: bool, uid: int) -> bool:
    changed = False
    access = access_acl(item)
    if access.get(USER, uid) is not None:
        _write(item, ACCESS, _without_account(access, uid, RX if folder else R))
        changed = True
    default = default_acl(item) if folder else None
    if default is not None and default.get(USER, uid) is not None:
        released = _without_account(default, uid, RX)
        _write(item, DEFAULT, released if released.named() else None)
        changed = True
    return changed


def _without_account(acl: Acl, uid: int, widest: int) -> Acl:
    released = acl.without(USER, uid)
    if released.named():
        return released.setting(MASK, released.group_class() & widest)

    mask = released.get(MASK)
    group = released.get(GROUP_OBJ)
    released = released.without(MASK)
    if group is None:
        return released
    return released.setting(GROUP_OBJ, group.perm & (mask.perm if mask else RWX) & widest)


# ---- the folders above a repository ----------------------------------------------------------------------------------


def grant_passage(root: Path, share_account: str) -> list[str]:
    """Let the share account pass through the folders above a repository's folder, which Samba needs to open the share
    as that account: an entry with execute alone on each folder this server's account owns and others may not pass.

    Returns the folders given an entry, and refuses a folder of another owner that others may not pass, with the
    command that opens it."""
    uid, own = account_id(share_account), os.geteuid()
    blocked: list[Path] = []
    for parent in Path(root).parents:
        status = os.stat(parent)
        access = access_acl(parent)
        if status.st_mode & stat.S_IXOTH or access.rights_of(uid) & EXECUTE:
            continue
        blocked.append(parent)
    others = [parent for parent in blocked if os.stat(parent).st_uid != own]
    if others:
        parent = others[0]
        raise PosixAclError(
            f"the share account {share_account} may not pass through {parent}, which belongs to "
            f"{_user_name(os.stat(parent).st_uid)} and lets other accounts nothing, so Samba could not open the share "
            f"as that account. Let it pass with setfacl -m u:{share_account}:x {parent} as root, or keep the "
            "repository in a folder other accounts may pass through"
        )
    for parent in blocked:
        access = access_acl(parent)
        entry = access.get(USER, uid)
        given = access.setting(USER, (entry.perm if entry else 0) | EXECUTE, uid)
        _write(parent, ACCESS, given.setting(MASK, given.group_class()))
    return [str(parent) for parent in blocked]


def revoke_passage(folders: Iterable[str], share_account: str) -> None:
    """Take the entries grant_passage gave off the folders again; folders that are gone are skipped."""
    uid = account_id(share_account)
    for name in folders:
        parent = Path(name)
        if not parent.is_dir():
            continue
        access = access_acl(parent)
        if access.get(USER, uid) is None:
            continue
        released = access.without(USER, uid)
        if released.named():
            _write(parent, ACCESS, released.setting(MASK, released.group_class()))
        else:
            _write(parent, ACCESS, released.without(MASK))


# ---- the check of a protected share ----------------------------------------------------------------------------------


@dataclass
class ProbeReport:
    left: str | None
    seconds: float


def probe_share(root: Path, share_account: str, as_share: Callable[[str], str | None]) -> ProbeReport:
    """The check of a protected share: this server makes a probe chain folder and session and opens the session, the
    share account writes a file and a folder into it through Samba and is refused a write into the repository's folder
    and the chain folder, what it wrote belongs to this server's account, this server locks the session, and the share
    account must then read it and be refused every change. The probe is deleted at the end.

    as_share runs smbclient commands on the share as the share account and returns why they failed, or None.
    Raises ProbeFailed with the first unmet expectation and its fix."""
    started = time.monotonic()
    own = _user_name(os.geteuid())
    probe = Path(root) / f"abr-lock-check-{secrets.token_hex(3)}"
    chain = probe / "job" / "vm"
    session = chain / "session"
    file, folder = session / "probe.abrd", session / "sub"

    def remote(item: Path) -> str:
        return "\\".join(item.relative_to(root).parts)

    with tempfile.TemporaryDirectory(prefix="abr-share-probe-") as work:
        data, copy = Path(work) / "probe", Path(work) / "read"
        data.write_bytes(b"AltaStor Backup protected share probe\n")

        def writes_into(where: Path) -> bool:
            name = remote(where / "abr-check.bin")
            return as_share(f'put "{data}" "{name}"; del "{name}"') is None

        try:
            for made in (probe, chain.parent, chain, session):
                made.mkdir()
                os.chmod(made, 0o750)
            open_session(session, share_account)
            refusal = as_share(f'put "{data}" "{remote(file)}"; mkdir "{remote(folder)}"')
            if refusal is not None:
                raise ProbeFailed(
                    f"the share account {share_account} cannot write into a session opened for it ({refusal}): Samba "
                    "must serve the share without force user and with inherit acls = yes"
                )
            if writes_into(root):
                raise ProbeFailed(
                    f"the share account {share_account} can write into the repository's folder {root}: Samba still "
                    f"writes into the share as {own} (force user)"
                )
            if writes_into(chain.parent) or writes_into(chain):
                raise ProbeFailed(
                    f"the share account {share_account} can write into a folder this server made: protect the share "
                    "again (abr repo share protect on), which gives it Read & execute there"
                )
            for item in (file, folder):
                owner = os.lstat(item).st_uid
                if owner != os.geteuid():
                    raise ProbeFailed(
                        f"what the share account writes belongs to {_user_name(owner)}, not to {own}: Samba must serve "
                        "the share with inherit owner = unix only"
                    )
            try:
                lock_session(session, share_account)
            except PosixAclError as exc:
                raise ProbeFailed(f"a session cannot be locked: {exc}") from exc
            if as_share(f'get "{remote(file)}" "{copy}"') is not None:
                raise ProbeFailed(
                    f"the share account {share_account} cannot read a locked session, so restores would fail"
                )
            for what, commands in (
                ("overwrite a backup file", f'put "{data}" "{remote(file)}"'),
                ("delete a backup file", f'del "{remote(file)}"'),
                ("rename a backup file", f'rename "{remote(file)}" "{remote(file)}.x"'),
                ("add a file", f'put "{data}" "{remote(session / "new.bin")}"'),
                ("delete a folder", f'rmdir "{remote(folder)}"'),
            ):
                if as_share(commands) is None:
                    raise ProbeFailed(f"the share account {share_account} could still {what} in a locked session")
        finally:
            shutil.rmtree(probe, ignore_errors=True)
    return ProbeReport(str(probe) if probe.exists() else None, time.monotonic() - started)
