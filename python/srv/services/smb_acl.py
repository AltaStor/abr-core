# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Backup session ACLs in SMB repositories, read and written with smbcacls as the repository's core account.

The core account opens a session folder for the host account with one Modify entry that what the host creates inherits.
After the backup it locks the session: it drops that entry, limits every entry of the host account on each item below
to Read & execute, takes ownership of each item, and reads everything back.

Every write sends the DACL alone (--set-security-info=4): smbcacls otherwise sends the owner and group too, which the
server refuses on items another account owns.
The lock walks the session item by item instead of relying on inheritance: smbcacls writes a folder's DACL without the
auto-inherited flag unless the SDDL carries AR, and files then hold explicit copies of the session's entries that
--propagate-inheritance does not reach.
The items are found through the core's own mount of the share, so listing them costs no SMB calls.

This module needs nothing beyond the standard library, so it also runs where only smbclient and Python are installed.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

from ..core.server_defaults import env_int
from ..core.share_accounts import account_parts

READ_EXECUTE = 0x1200A9
MODIFY = 0x1301BF
FULL_CONTROL = 0x1F01FF
WRITE_RIGHTS = FULL_CONTROL & ~READ_EXECUTE
DACL_ONLY = "--set-security-info=4"
SID_PATTERN = re.compile(r"S-1-\d+(?:-\d+)+")

RIGHT_CODES = {
    "FA": FULL_CONTROL,
    "FR": 0x120089,
    "FW": 0x120116,
    "FX": 0x1200A0,
    "SD": 0x10000,
    "RC": 0x20000,
    "WD": 0x40000,
    "WO": 0x80000,
    "CC": 0x1,
    "DC": 0x2,
    "LC": 0x4,
    "SW": 0x8,
    "RP": 0x10,
    "WP": 0x20,
    "DT": 0x40,
    "LO": 0x80,
    "CR": 0x100,
}
# Generic rights mapped to what they mean on files and folders, so that a mask can be limited to reading.
GENERIC_CODES = {"GA": FULL_CONTROL, "GR": 0x120089, "GW": 0x120116, "GX": 0x1200A0}
GENERIC_BITS = {0x10000000: FULL_CONTROL, 0x80000000: 0x120089, 0x40000000: 0x120116, 0x20000000: 0x1200A0}
DACL_FLAGS = ("P", "AR", "AI", "NO_ACCESS_CONTROL")
NOISE = ("failed to lookup domain sid", "RPC fault code")


class SmbAclError(Exception):
    """A session could not be opened, locked or checked; the message says which item and why."""


def rights_mask(rights: str) -> int:
    """An SDDL access mask, hexadecimal or two-letter codes, with generic rights mapped to file rights."""
    text = str(rights or "").strip()
    if text.lower().startswith("0x"):
        mask = int(text, 16)
    elif text.isdigit():
        mask = int(text)
    else:
        if len(text) % 2:
            raise SmbAclError(f"Unknown access rights {text!r} in an ACL")
        mask = 0
        for index in range(0, len(text), 2):
            code = text[index : index + 2]
            if code not in RIGHT_CODES and code not in GENERIC_CODES:
                raise SmbAclError(f"Unknown access right {code!r} in an ACL")
            mask |= RIGHT_CODES.get(code) or GENERIC_CODES[code]
    for bit, meaning in GENERIC_BITS.items():
        if mask & bit:
            mask = (mask & ~bit) | meaning
    return mask


@dataclass(frozen=True)
class Ace:
    kind: str
    flags: str
    rights: str
    object_type: str = ""
    inherited_object_type: str = ""
    sid: str = ""
    rest: tuple[str, ...] = ()

    @classmethod
    def parse(cls, text: str) -> "Ace":
        parts = text.split(";")
        if len(parts) < 6:
            raise SmbAclError(f"Cannot read the ACL entry ({text})")
        return cls(parts[0], parts[1], parts[2], parts[3], parts[4], parts[5], tuple(parts[6:]))

    def text(self) -> str:
        fields = (self.kind, self.flags, self.rights, self.object_type, self.inherited_object_type, self.sid)
        return "(" + ";".join([*fields, *self.rest]) + ")"

    @property
    def mask(self) -> int:
        return rights_mask(self.rights)

    @property
    def inherited(self) -> bool:
        return "ID" in [self.flags[index : index + 2] for index in range(0, len(self.flags), 2)]

    def allows(self, sid: str) -> bool:
        return self.kind == "A" and self.sid == sid


@dataclass
class SecurityDescriptor:
    owner: str | None
    group: str | None
    dacl_flags: list[str] = field(default_factory=list)
    aces: list[Ace] = field(default_factory=list)

    @classmethod
    def parse(cls, text: str) -> "SecurityDescriptor":
        """The owner, group and DACL of SDDL as smbcacls --sddl prints it: O:<sid>G:<sid>D:<flags>(<ace>)..."""
        line = next((line.strip() for line in str(text).splitlines() if re.match(r"^\s*(O:|G:|D:)", line)), "")
        match = re.match(
            r"^(?:O:(?P<owner>S(?:-\d+)+|[A-Z]{2}))?(?:G:(?P<group>S(?:-\d+)+|[A-Z]{2}))?"
            r"D:(?P<flags>[A-Z_]*)(?P<aces>(?:\([^)]*\))*)",
            line,
        )
        if not match:
            raise SmbAclError(f"Cannot read the security descriptor ({line or 'nothing was printed'})")
        flags = re.findall(r"NO_ACCESS_CONTROL|AR|AI|P", match.group("flags"))
        aces = [Ace.parse(ace) for ace in re.findall(r"\(([^)]*)\)", match.group("aces"))]
        return cls(match.group("owner"), match.group("group"), flags, aces)

    def dacl_sddl(self) -> str:
        flags = "".join(flag for flag in DACL_FLAGS if flag in self.dacl_flags)
        return "D:" + flags + "".join(ace.text() for ace in self.aces)


def opening_entry(host_sid: str) -> Ace:
    """Modify for the session folder and, through OICI, for everything created in it."""
    return Ace("A", "OICI", f"0x{MODIFY:x}", sid=host_sid)


def opened(descriptor: SecurityDescriptor, host_sid: str) -> SecurityDescriptor:
    """The session folder's DACL with the host's Modify entry first; AR and AI make the new items inherit it."""
    entry = opening_entry(host_sid)
    flags = [*descriptor.dacl_flags, *(flag for flag in ("AR", "AI") if flag not in descriptor.dacl_flags)]
    return SecurityDescriptor(None, None, flags, [entry, *(ace for ace in descriptor.aces if ace != entry)])


def locking_entry(host_sid: str) -> Ace:
    return Ace("D", "", f"0x{WRITE_RIGHTS:x}", sid=host_sid)


def _denies_write(ace: Ace, host_sid: str) -> bool:
    flags = [ace.flags[index : index + 2] for index in range(0, len(ace.flags), 2)]
    return ace.kind == "D" and ace.sid == host_sid and "IO" not in flags and ace.mask & WRITE_RIGHTS == WRITE_RIGHTS


def _is_locking_entry(ace: Ace, host_sid: str) -> bool:
    return ace.kind == "D" and ace.sid == host_sid and not ace.flags and ace.mask == WRITE_RIGHTS


def locked(descriptor: SecurityDescriptor, host_sid: str, *, session_folder: bool) -> SecurityDescriptor | None:
    """The DACL with an entry first that denies the host write, and every allow entry of the host limited to Read &
    execute, or None when it is so already.

    On the session folder itself the host's own entries go, the one that opened it among them: what the folder
    inherits from the chain folder still lets the host read it."""
    current = descriptor.aces
    first = current[0] if current and _is_locking_entry(current[0], host_sid) else locking_entry(host_sid)
    aces: list[Ace] = [first]
    for ace in current:
        if _is_locking_entry(ace, host_sid):
            continue
        if ace.allows(host_sid):
            if session_folder and not ace.inherited:
                continue
            mask = ace.mask & READ_EXECUTE
            if not mask:
                continue
            if mask != ace.mask:
                ace = replace(ace, rights=f"0x{mask:x}")
        if ace not in aces:
            aces.append(ace)
    if aces == current:
        return None
    return SecurityDescriptor(None, None, list(descriptor.dacl_flags), aces)


def lock_problems(descriptor: SecurityDescriptor, host_sid: str, core_sid: str | None) -> list[str]:
    """What still lets the host change an item after the lock, and an owner other than the core account."""
    problems = [
        f"the host account still has {ace.text()}"
        for ace in descriptor.aces
        if ace.allows(host_sid) and ace.mask & ~READ_EXECUTE
    ]
    first_write = next(
        (index for index, ace in enumerate(descriptor.aces) if ace.kind != "D" and ace.mask & WRITE_RIGHTS), None
    )
    denied = next((index for index, ace in enumerate(descriptor.aces) if _denies_write(ace, host_sid)), None)
    if denied is None or (first_write is not None and first_write < denied):
        problems.append("no entry ahead of the others denies the host account write, as a group entry may give it")
    if core_sid and descriptor.owner != core_sid:
        problems.append(f"it is owned by {descriptor.owner or 'nobody'}, not by the repository's account")
    return problems


def session_items(session: Path) -> list[Path]:
    """The folders and files below a session folder, parents before their contents, as the core's mount shows them."""
    found: list[Path] = []
    for folder, folders, files in os.walk(session, followlinks=False):
        folders.sort()
        base = Path(folder)
        found.extend(base / name for name in folders)
        found.extend(base / name for name in sorted(files))
    return found


@dataclass(frozen=True)
class ShareAccess:
    """Where a repository's share is, the folder of the share its path is mounted from, and the account to use."""

    server: str
    share: str
    folder: tuple[str, ...]
    root: Path
    username: str
    domain: str
    password: str

    @classmethod
    def of(cls, repository: dict[str, Any], *, account: str, password: str) -> "ShareAccess":
        metadata = repository.get("metadata") if isinstance(repository.get("metadata"), dict) else {}
        server = str(repository.get("server") or metadata.get("server") or "").strip().strip("\\/")
        share = str(repository.get("share") or metadata.get("share") or "").replace("\\", "/").strip("/")
        parts = [part for part in share.split("/") if part]
        if not server or not parts:
            raise SmbAclError(f"Repository {repository.get('name')} names no share to work on")
        user, domain = account_parts(account)
        if not user or not password:
            raise SmbAclError(f"Repository {repository.get('name')} has no account to work on its share with")
        root = Path(str(repository.get("path") or "")).expanduser().resolve()
        return cls(server, parts[0], tuple(parts[1:]), root, user, domain, str(password))

    @property
    def service(self) -> str:
        return f"//{self.server}/{self.share}"

    @property
    def unc(self) -> str:
        return "\\\\" + "\\".join([self.server, self.share, *self.folder])

    def remote_path(self, local: Path) -> str:
        """An item of the core's mount as a path in the share."""
        try:
            relative = Path(local).resolve().relative_to(self.root)
        except ValueError:
            raise SmbAclError(f"{local} is outside the repository's folder {self.root}") from None
        return "\\".join([*self.folder, *relative.parts])


class Smbcacls:
    """smbcacls and rpcclient as one account, with its password in a private file while the object is open."""

    def __init__(
        self,
        access: ShareAccess,
        *,
        smbcacls: str = "smbcacls",
        rpcclient: str = "rpcclient",
        smbclient: str = "smbclient",
        timeout: float | None = None,
        environment: dict[str, str] | None = None,
    ) -> None:
        self.access = access
        self.smbcacls = smbcacls
        self.rpcclient = rpcclient
        self.smbclient = smbclient
        self.timeout = timeout if timeout is not None else env_int("ALTASTOR_SMB_ACL_CALL_SECONDS")
        self.environment = environment
        self.calls = 0
        self._work: tempfile.TemporaryDirectory | None = None
        self._auth: Path | None = None

    def __enter__(self) -> "Smbcacls":
        self._work = tempfile.TemporaryDirectory(prefix="abr-smb-acl-")
        auth = Path(self._work.name) / "auth"
        descriptor = os.open(auth, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(f"username={self.access.username}\npassword={self.access.password}\n")
            if self.access.domain:
                handle.write(f"domain={self.access.domain}\n")
        self._auth = auth
        return self

    def __exit__(self, *exc: object) -> None:
        if self._work is not None:
            self._work.cleanup()
        self._work = None
        self._auth = None

    def _run(self, argv: list[str], what: str) -> str:
        if self._auth is None:
            raise SmbAclError("The SMB account is not ready: open the ACL session first")
        self.calls += 1
        try:
            done = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
                env={**os.environ, **self.environment} if self.environment else None,
            )
        except FileNotFoundError as exc:
            raise SmbAclError(f"{Path(argv[0]).name} is not installed on this server (package smbclient)") from exc
        except subprocess.TimeoutExpired as exc:
            raise SmbAclError(f"{what}: {self.access.server} did not answer within {self.timeout:g} s") from exc
        except OSError as exc:
            raise SmbAclError(f"{what}: {Path(argv[0]).name} could not be run: {exc}") from exc
        lines = [
            line.strip()
            for line in (done.stdout + "\n" + done.stderr).splitlines()
            if line.strip() and not any(noise in line for noise in NOISE)
        ]
        status = re.findall(r"NT_STATUS_[A-Z_]+", "\n".join(lines))
        if done.returncode != 0 or status or any("Failed" in line or "can't apply" in line for line in lines):
            reason = status[-1] if status else (lines[-1] if lines else f"exit code {done.returncode}")
            raise SmbAclError(f"{what}: {reason}")
        return done.stdout

    def _smbcacls(self, local: Path, *options: str, what: str) -> str:
        return self._run(
            [
                self.smbcacls,
                self.access.service,
                self.access.remote_path(local),
                "-A",
                str(self._auth),
                "--client-protection=encrypt",
                *options,
            ],
            what,
        )

    def label(self, local: Path) -> str:
        path = self.access.remote_path(local)
        return f"\\\\{self.access.server}\\{self.access.share}" + (f"\\{path}" if path else "")

    def read(self, local: Path) -> SecurityDescriptor:
        output = self._smbcacls(local, "--sddl", what=f"Cannot read the permissions of {self.label(local)}")
        return SecurityDescriptor.parse(output)

    def write_dacl(self, local: Path, descriptor: SecurityDescriptor) -> None:
        self._smbcacls(
            local,
            "--sddl",
            DACL_ONLY,
            "-S",
            descriptor.dacl_sddl(),
            what=f"Cannot change the permissions of {self.label(local)}",
        )

    def grants_itself(self, local: Path, sid: str) -> bool:
        """Whether the account may add a Full Control entry for a SID to an item, writing the DACL alone; the check
        of a share uses it to prove that the host account may not."""
        try:
            self._smbcacls(local, DACL_ONLY, "-a", f"ACL:{sid}:ALLOWED/0x0/FULL", what="DACL write")
        except SmbAclError:
            return False
        return True

    def take_ownership(self, local: Path, sid: str) -> None:
        self._smbcacls(local, "-C", sid, what=f"Cannot take ownership of {self.label(local)}")

    def lookup_sid(self, account: str) -> str:
        """The SID the file server knows an account by."""
        name = account.replace('"', "")
        output = self._run(
            [
                self.rpcclient,
                self.access.server,
                "-A",
                str(self._auth),
                "--client-protection=encrypt",
                "-c",
                f'lookupnames "{name}"',
            ],
            f"Cannot look up the account {account} on {self.access.server}",
        )
        for line in output.splitlines():
            found = re.search(rf"\s({SID_PATTERN.pattern})\s+\((?P<kind>[^:)]*):\s*\d+\)", line)
            if not found:
                continue
            sid, kind = found.group(1), found.group("kind").strip()
            if kind.lower() != "user":
                raise SmbAclError(f"{account} is a {kind.lower()} on {self.access.server}, not a user account")
            if sid.startswith("S-1-22-"):
                # Samba's SID for a Unix user without an SMB account, which never opens a share.
                raise SmbAclError(f"{self.access.server} has no SMB account {account}, only a Unix user of that name")
            return sid
        raise SmbAclError(f"{self.access.server} does not know the account {account}")


LOGON_REFUSED = (
    "NT_STATUS_LOGON_FAILURE",
    "NT_STATUS_WRONG_PASSWORD",
    "NT_STATUS_ACCOUNT_DISABLED",
    "NT_STATUS_ACCOUNT_LOCKED_OUT",
    "NT_STATUS_ACCOUNT_EXPIRED",
    "NT_STATUS_PASSWORD_EXPIRED",
    "NT_STATUS_PASSWORD_MUST_CHANGE",
    "NT_STATUS_ACCOUNT_RESTRICTION",
    "NT_STATUS_INVALID_LOGON_HOURS",
    "NT_STATUS_INVALID_WORKSTATION",
)

UNREACHABLE = (
    "NT_STATUS_HOST_UNREACHABLE",
    "NT_STATUS_NETWORK_UNREACHABLE",
    "NT_STATUS_IO_TIMEOUT",
    "NT_STATUS_CONNECTION_REFUSED",
    "NT_STATUS_CONNECTION_RESET",
    "NT_STATUS_CONNECTION_DISCONNECTED",
)


@dataclass(frozen=True)
class ProbeRefusal:
    """Where an account's write into a folder of the share stopped: at logon, at the share, or at the write itself."""

    stage: str
    status: str


def smbclient(acl: Smbcacls, commands: str, what: str) -> ProbeRefusal | None:
    """Run smbclient commands on the share with the object's account; None when all of them worked, otherwise where
    the account was stopped: at logon, at the share, or at an operation."""
    if acl._auth is None:
        raise SmbAclError("The SMB account is not ready: open the ACL session first")
    argv = [
        acl.smbclient,
        acl.access.service,
        "-A",
        str(acl._auth),
        "--client-protection=encrypt",
        "-c",
        commands,
    ]
    acl.calls += 1
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=acl.timeout,
            check=False,
            env={**os.environ, **acl.environment} if acl.environment else None,
        )
    except FileNotFoundError as exc:
        raise SmbAclError("smbclient is not installed on this server (package smbclient)") from exc
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SmbAclError(f"{what} did not finish: {exc}") from exc
    text = done.stdout + "\n" + done.stderr
    status = re.findall(r"NT_STATUS_[A-Z_]+", text)
    if done.returncode == 0 and not status:
        return None
    found = status[0] if status else f"exit code {done.returncode}"
    if found in LOGON_REFUSED or "session setup failed" in text:
        return ProbeRefusal("logon", found)
    if "tree connect failed" in text or found == "NT_STATUS_BAD_NETWORK_NAME":
        return ProbeRefusal("share", found)
    return ProbeRefusal("write", found)


def scratch_file(acl: Smbcacls) -> Path:
    """A small local file to write through the share, in the object's private folder."""
    if acl._auth is None:
        raise SmbAclError("The SMB account is not ready: open the ACL session first")
    source = acl._auth.parent / "probe"
    if not source.exists():
        source.write_bytes(b"AltaStor Backup write probe\n")
    return source


def write_probe(acl: Smbcacls, folder: Path) -> ProbeRefusal | None:
    """Write a small file into a folder of the share and delete it again with the object's account; None when the
    account may do both."""
    source = scratch_file(acl)
    name = f"abr-write-probe-{secrets.token_hex(4)}"
    remote = "\\".join(part for part in (acl.access.remote_path(folder), name) if part)
    return smbclient(acl, f'put "{source}" "{remote}"; del "{remote}"', f"The write probe into {acl.label(folder)}")


def read_probe(acl: Smbcacls, folder: Path) -> ProbeRefusal | None:
    remote = acl.access.remote_path(folder)
    listing = f'ls "{remote}\\*"' if remote else "ls"
    return smbclient(acl, listing, f"The read probe of {acl.label(folder)}")


def host_write_problems(
    core: Smbcacls, host: Smbcacls, session: Path, host_name: str, checked: dict[str, str] | None = None
) -> list[str]:
    checked = {} if checked is None else checked
    if checked.get(""):
        raise SmbAclError(checked[""])
    source = scratch_file(host)
    root = host.access.root
    problems: list[str] = []
    folder = Path(session).resolve().parent
    while True:
        key = str(folder)
        if key not in checked:
            name = f"abr-write-probe-{secrets.token_hex(4)}"
            label = host.label(folder)
            remote = "\\".join(part for part in (host.access.remote_path(folder), name) if part)
            refusal = smbclient(host, f'put "{source}" "{remote}"', f"The host account's write check on {label}")
            if refusal is None:
                left = smbclient(core, f'del "{remote}"', f"Deleting the write check from {label}")
                checked[key] = f"it can write into {label}" + (
                    f" (its check file {name} is left there: delete it)" if left is not None else ""
                )
            elif refusal.stage == "write" and refusal.status == "NT_STATUS_ACCESS_DENIED":
                checked[key] = ""
            else:
                reason = f"the host account {host_name} could not be checked on {label} ({refusal.status})"
                if refusal.stage in ("logon", "share"):
                    checked[""] = reason
                raise SmbAclError(reason)
        if checked[key]:
            problems.append(checked[key])
        if folder == root or root not in folder.parents:
            break
        folder = folder.parent
    return problems


def is_open(descriptor: SecurityDescriptor, host_sid: str) -> bool:
    """Whether a session folder carries the entry that opens it for the host account."""
    return opening_entry(host_sid) in descriptor.aces


def open_session(acl: Smbcacls, session: Path, host_sid: str) -> None:
    """Let the host account write into a session folder the core made, and into what it creates there."""
    descriptor = acl.read(session)
    acl.write_dacl(session, opened(descriptor, host_sid))


@dataclass
class LockReport:
    items: int
    changed: int
    owned: int
    calls: int
    seconds: float


def lock_session(
    acl: Smbcacls, session: Path, host_sid: str, core_sid: str, *, below: Iterable[Path] | None = None
) -> LockReport:
    """Take every right to change a session away from the host account, keeping Read, and make the core account the
    owner of each item; then read everything back and refuse a session that is still not locked.

    The items below the session come from the core's mount unless they are given."""
    started = time.monotonic()
    calls = acl.calls
    items = [session, *(session_items(session) if below is None else below)]
    changed = owned = 0
    for item in items:
        descriptor = acl.read(item)
        limited = locked(descriptor, host_sid, session_folder=item == session)
        if descriptor.owner != core_sid:
            try:
                acl.take_ownership(item, core_sid)
            except SmbAclError:
                if limited is not None:
                    acl.write_dacl(item, limited)
                raise
            owned += 1
            if limited is None:
                limited = SecurityDescriptor(None, None, list(descriptor.dacl_flags), list(descriptor.aces))
        if limited is not None:
            acl.write_dacl(item, limited)
            changed += 1
    problems = check_locked(acl, items, host_sid, core_sid)
    if problems:
        shown = "; ".join(problems[:3]) + (f"; and {len(problems) - 3} more" if len(problems) > 3 else "")
        raise SmbAclError(f"The session is not locked: {shown}")
    return LockReport(len(items), changed, owned, acl.calls - calls, time.monotonic() - started)


def check_locked(acl: Smbcacls, items: Iterable[Path], host_sid: str, core_sid: str | None) -> list[str]:
    """Problems that would let the host change the given items, read from the file server."""
    return [
        f"{acl.label(item)}: {problem}"
        for item in items
        for problem in lock_problems(acl.read(item), host_sid, core_sid)
    ]


# ---- the check of a share --------------------------------------------------------------------------------------------


class ProbeFailed(SmbAclError):
    """The share did not meet an expectation of the check; the message says which and how to fix it."""


@dataclass
class ProbeReport:
    sids: dict[str, str]
    left: str | None
    calls: int
    seconds: float


def _host_reason(refusal: ProbeRefusal, host_name: str, unc: str) -> str:
    if refusal.stage == "logon":
        return f"the file server refuses the host account {host_name} ({refusal.status}): check its password"
    if refusal.stage == "share":
        return f"the host account {host_name} may not open {unc} ({refusal.status}): give it share permission Change"
    return (
        f"the host account {host_name} cannot write into a session the repository's account opened for it "
        f"({refusal.status}): give it share permission Change, and make sure the file server keeps NT ACLs"
    )


def probe_share(core: Smbcacls, host: Smbcacls, *, host_name: str, core_name: str) -> ProbeReport:
    """The repository check of lock mode, all of it over SMB.

    The core account makes a probe chain folder and session, opens the session and locks it once the host account has
    written into it; the host account must write into the open session only, may not change the permissions of its
    own files, must read the locked session, and must be refused every change after the lock, with backup intent too.
    The core account deletes the probe at the end.
    Raises ProbeFailed with the first unmet expectation and its fix."""
    started = time.monotonic()
    calls = core.calls + host.calls
    unc = core.access.unc
    probe = core.access.root / f"abr-lock-check-{secrets.token_hex(3)}"
    chain = probe / "job" / "vm"
    session = chain / "session"
    file, folder = session / "probe.abrd", session / "sub"
    data = scratch_file(host)

    def remote(item: Path) -> str:
        return core.access.remote_path(item)

    def as_host(commands: str) -> ProbeRefusal | None:
        return smbclient(host, commands, f"The host account's check on {unc}")

    def host_writes_into(where: Path) -> bool:
        name = remote(where / "abr-check.bin")
        return as_host(f'put "{data}" "{name}"; del "{name}"') is None

    host_sid = core.lookup_sid(host_name)
    core_sid = core.lookup_sid(core_name)
    made = smbclient(
        core,
        f'mkdir "{remote(probe)}"; mkdir "{remote(chain.parent)}"; mkdir "{remote(chain)}"; mkdir "{remote(session)}"',
        "mkdir",
    )
    if made is not None:
        raise ProbeFailed(f"the repository's account {core_name} cannot make folders in {unc} ({made.status})")
    left: str | None = None
    try:
        open_session(core, session, host_sid)
        refusal = as_host(f'put "{data}" "{remote(file)}"; mkdir "{remote(folder)}"')
        if refusal is not None:
            raise ProbeFailed(_host_reason(refusal, host_name, unc))
        if host.grants_itself(file, host_sid):
            raise ProbeFailed(
                f"the host account {host_name} may change the permissions of the files it writes, which only share "
                f"permission Full allows: give it share permission Change on {unc}, not Full"
            )
        if host_writes_into(core.access.root):
            raise ProbeFailed(
                f"the host account {host_name} can write into the repository's folder {unc}: give it only Read & "
                "execute there, inherited by everything below"
            )
        if host_writes_into(chain.parent) or host_writes_into(chain):
            raise ProbeFailed(
                f"the host account {host_name} can write into a folder the repository's account made: give it only "
                f"Read & execute on {unc}, inherited by everything below"
            )
        try:
            lock_session(core, session, host_sid, core_sid, below=[folder, file])
        except ProbeFailed:
            raise
        except SmbAclError as exc:
            raise ProbeFailed(
                f"a session cannot be locked on {unc}: the file server does not keep NT ACLs as written, or refuses "
                f"the repository's account the change of owner ({exc})"
            ) from exc
        if as_host(f'get "{remote(file)}" "{data.parent / "read.bin"}"') is not None:
            raise ProbeFailed(
                f"the host account {host_name} cannot read a locked session, so restores would fail: give it Read & "
                f"execute on {unc}"
            )
        for what, commands in (
            ("overwrite a backup file", f'put "{data}" "{remote(file)}"'),
            ("delete a backup file", f'del "{remote(file)}"'),
            ("rename a backup file", f'rename "{remote(file)}" "{remote(file)}.x"'),
            ("add a file", f'put "{data}" "{remote(session / "new.bin")}"'),
        ):
            if as_host(commands) is None:
                raise ProbeFailed(
                    f"the host account {host_name} could still {what} in a locked session: the file server does not "
                    "apply the permissions the lock wrote, or the account gets more rights through a group"
                )
        if host.grants_itself(file, host_sid):
            raise ProbeFailed(f"the host account {host_name} could still change the permissions of a locked file")
        if as_host(f'backup; del "{remote(file)}"') is None:
            raise ProbeFailed(
                f"the host account {host_name} deleted a locked file with backup intent: it holds backup or restore "
                "privileges on the file server (Administrators or Backup Operators), which pass over every lock; use "
                "an account without them"
            )
    finally:
        try:
            removed = smbclient(core, f'deltree "{remote(probe)}"', "deltree") is None
        except SmbAclError:
            removed = False
        if not removed:
            left = core.label(probe)
    return ProbeReport(
        {"host": host_sid, "core": core_sid}, left, core.calls + host.calls - calls, time.monotonic() - started
    )
