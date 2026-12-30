# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import errno
import fcntl
import grp
import os
import pwd
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from python.srv.brokers import broker_core
from python.srv.brokers.broker_core import (
    FAILED,
    INVALID_REQUEST,
    REFUSED,
    BrokerError,
    Operation,
)

DESCRIPTION = "Root broker that adds and removes the Samba shares of AltaStor Backup repositories, one request per run."
SMB_CONF = Path("/etc/samba/smb.conf")
SHARES_CONF = Path("/etc/altastor-backup/samba-shares.conf")
LOCK_FILE = Path("/run/lock/altastor-backup-shares.lock")
SERVER_CONF = Path("/etc/altastor-backup/server.conf")
STATE_FOLDER = "/var/lib/altastor-backup"
KEY_FILE_SETTING = "ABR_CREDENTIAL_KEY_FILE"
SHARES_CONF_MODE = 0o640
FOLDER_MODE = 0o755
ACCOUNT_COMMENT = "AltaStor Backup SMB share"
ACL_LEFT_COMMENT = "AltaStor Backup SMB share, ACL entries left"
OUR_ACCOUNT_COMMENTS = frozenset({ACCOUNT_COMMENT, ACL_LEFT_COMMENT, "AltaStor Backup Hyper-V share"})
SHARE_PATTERN = re.compile(r"abr-[a-z0-9]{8}\$")
USER_PATTERN = re.compile(r"abr-smb-[a-z0-9]{8}")
PASSWORD_PATTERN = re.compile(r"[A-Za-z0-9]{32,128}")
LINE_BREAKING_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
SAMBA_TOOLS = ("smbd", "testparm", "smbpasswd", "pdbedit", "smbcontrol")
COMMAND_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
COMMAND_ENVIRONMENT = {"PATH": COMMAND_PATH, "LC_ALL": "C"}
COMMAND_TIMEOUT_SECONDS = 60
SHARE_SETTINGS = {
    "browseable": "no",
    "read only": "no",
    "guest ok": "no",
    "create mask": "0640",
    "directory mask": "0750",
    "server smb encrypt": "required",
}
# A protected share is served as the share account itself; what it writes belongs to the owner of the folder, the
# service account, and takes the folder's POSIX ACL, which lets it write into an open session only.
PROTECTED_SETTINGS = {
    "create mask": "0660",
    "directory mask": "0770",
    "inherit owner": "unix only",
    "inherit acls": "yes",
    "map archive": "no",
}
ADD_FIELDS = ("share", "user", "password", "path")
ADD_OPTIONS = ("protected",)
REMOVE_FIELDS = ("share", "user")
PROTECT_FIELDS = ("share", "user", "protected")
CLOSED = 0
CLOSE_FAILED = 1
CLOSED_WITHOUT_RELOAD = 2
ACCOUNTS_LEFT = 3
ACL_ACCESS = "system.posix_acl_access"
ACL_DEFAULT = "system.posix_acl_default"
ACL_VERSION = 2
ACL_HEADER = struct.Struct("<I")
ACL_ENTRY = struct.Struct("<HHI")
ACL_USER, ACL_GROUP_OBJ, ACL_GROUP, ACL_MASK = 0x02, 0x04, 0x08, 0x10
READ_ONLY, READ_EXECUTE, ALL_RIGHTS = 4, 5, 7


@dataclass(frozen=True, slots=True)
class Samba:
    service_user: str
    smb_conf: Path = SMB_CONF
    shares_conf: Path = SHARES_CONF
    lock_file: Path = LOCK_FILE
    server_conf: Path = SERVER_CONF
    state_folders: tuple[str, ...] = (STATE_FOLDER,)
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
    which: Callable[[str], str | None] = field(default=lambda tool: shutil.which(tool, path=COMMAND_PATH))
    chown: Callable[[str, int, int], None] = os.chown

    @property
    def include_line(self) -> str:
        return f"include = {self.shares_conf}"


def _command(samba: Samba, argv: Sequence[str], *, stdin: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        done = samba.run(
            list(argv),
            input=stdin,
            capture_output=True,
            text=True,
            env=COMMAND_ENVIRONMENT,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BrokerError(FAILED, f"{argv[0]} could not be run: {exc}") from exc

    if check and done.returncode != 0:
        lines = [line for line in (done.stderr or done.stdout or "").splitlines() if line.strip()]
        raise BrokerError(FAILED, f"{' '.join(argv[:2])} failed: {lines[-1].strip() if lines else f'exit status {done.returncode}'}")
    return done


def _service_account(samba: Samba) -> pwd.struct_passwd:
    try:
        return pwd.getpwnam(samba.service_user)
    except KeyError as exc:
        raise BrokerError(REFUSED, f"there is no account {samba.service_user} for the shared folders to belong to") from exc


def _arguments(arguments: Mapping[str, Any], names: Sequence[str], options: Sequence[str] = ()) -> dict[str, str]:
    given = set(arguments)
    texts = all(isinstance(value, str) for value in arguments.values())
    if not set(names) <= given or not given <= {*names, *options} or not texts:
        allowed = f"exactly {', '.join(names)}" + (f", and maybe {', '.join(options)}" if options else "")
        raise BrokerError(INVALID_REQUEST, f"the arguments must be {allowed}, each a text")
    return {name: str(arguments[name]) for name in given}


def _flag(value: str, what: str) -> bool:
    if value not in ("yes", "no"):
        raise BrokerError(INVALID_REQUEST, f"{what} must be yes or no")
    return value == "yes"


def _section(samba: Samba, folder: Path, user: str, group: str, *, protected: bool) -> dict[str, str]:
    """A share's settings: served as the service account, or in protected mode as the share account itself."""
    section = {"path": str(folder), **SHARE_SETTINGS, "valid users": user}
    if protected:
        section.update(PROTECTED_SETTINGS)
    else:
        section.update({"force user": samba.service_user, "force group": group})
    return section


def _check_name(value: str, pattern: re.Pattern[str], what: str, example: str) -> str:
    if not pattern.fullmatch(value):
        raise BrokerError(INVALID_REQUEST, f"the {what} must look like {example}")
    return value


def _line_problem(value: str) -> str | None:
    if any(unicodedata.category(character) in LINE_BREAKING_CATEGORIES for character in value):
        return "holds a line break or another control character"
    if value != value.strip():
        return "starts or ends with a space"
    if value.endswith("\\"):
        return "ends with a backslash"
    return None


def _check_folder(samba: Samba, raw: str) -> tuple[Path, str]:
    if not raw.startswith("/"):
        raise BrokerError(INVALID_REQUEST, "the folder must be an absolute path")
    problem = _line_problem(raw)
    if problem:
        raise BrokerError(
            REFUSED,
            f"the folder {raw!r} {problem}, which the Samba configuration cannot hold as one line; "
            "choose a folder with another name",
        )
    if not os.path.isdir(raw):
        raise BrokerError(REFUSED, f"{raw} is not a folder")
    if os.path.realpath(raw) != raw:
        raise BrokerError(REFUSED, f"{raw} must be given without symbolic links or relative parts")
    if "%" in raw:
        raise BrokerError(
            REFUSED,
            f"{raw} holds %, which Samba reads as a macro (%U the connecting account, %m the client's name and so on), "
            "so the share would serve another folder; choose a folder whose name has no %",
        )
    if "  " in raw:
        raise BrokerError(
            REFUSED,
            f"{raw!r} holds two spaces in a row, which Samba reads as one, so the share would serve another folder; "
            "choose a folder whose path has single spaces only",
        )
    _refuse_server_state(samba, raw)

    status = os.stat(raw)
    if status.st_uid != _service_account(samba).pw_uid:
        owner = _user_name(status.st_uid)
        raise BrokerError(REFUSED, f"{raw} belongs to {owner}, not to {samba.service_user}; only a folder of {samba.service_user} is shared")
    return Path(raw), _group_name(status.st_gid)


def _configured_key_folder(server_conf: Path) -> str | None:
    try:
        status = server_conf.stat()
        if status.st_uid != 0 or status.st_mode & 0o022:
            return None
        lines = server_conf.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    value = None
    for line in lines:
        name, sign, raw = line.strip().partition("=")
        if sign and name.strip().removeprefix("export ").strip() == KEY_FILE_SETTING:
            value = raw.strip().strip("\"'")
    return os.path.dirname(value) if value and value.startswith("/") else None


def _server_state(samba: Samba) -> list[tuple[str, str]]:
    state = "the server's state folder, with its credentials key and catalog identity"
    folders = [(folder, state) for folder in samba.state_folders]
    configured = _configured_key_folder(samba.server_conf)
    if configured:
        folders.append((configured, state))
    folders.append((_service_account(samba).pw_dir, f"the home folder of {samba.service_user}, the server's account"))
    return [(os.path.realpath(folder), what) for folder, what in folders if folder and folder.startswith("/")]


def _refuse_server_state(samba: Samba, raw: str) -> None:
    for folder, what in _server_state(samba):
        if raw == folder:
            reason = f"{raw} is {what}"
        elif Path(raw) in Path(folder).parents:
            reason = f"{raw} holds {folder}, {what}"
        else:
            continue
        raise BrokerError(REFUSED, f"{reason}; it is never shared, whoever owns it. Only a repository folder is shared, which may lie inside it")


def _user_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid {uid}"


def _group_name(gid: int) -> str:
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return str(gid)


def parse_sections(text: str) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    name = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1]
            sections[name] = {}
        elif name is not None and "=" in line and not line.startswith(("#", ";")):
            key, _, value = line.partition("=")
            sections[name][key.strip().lower()] = value.strip()
    return sections


def render_sections(sections: Mapping[str, Mapping[str, str]]) -> str:
    for name, values in sections.items():
        for text in (name, *values, *values.values()):
            if text and text.splitlines() != [text]:
                raise BrokerError(REFUSED, f"the share {name!r} is not written: {text!r} holds a line break")
    blocks = [f"[{name}]\n" + "".join(f"    {key} = {value}\n" for key, value in values.items()) for name, values in sections.items()]
    return "\n".join(blocks)


def _our_sections(samba: Samba) -> dict[str, dict[str, str]]:
    return parse_sections(samba.shares_conf.read_text()) if samba.shares_conf.is_file() else {}


def _configured_names(samba: Samba) -> set[str]:
    return {name.lower() for name in parse_sections(_command(samba, ["testparm", "-s", str(samba.smb_conf)], check=False).stdout)}


def _parameter(samba: Samba, name: str) -> str:
    return _command(samba, ["testparm", "-s", f"--parameter-name={name}", str(samba.smb_conf)], check=False).stdout.strip().lower()


def smbd_running(samba: Samba) -> bool:
    return _command(samba, ["systemctl", "is-active", "--quiet", "smbd"], check=False).returncode == 0


def _preflight(samba: Samba) -> None:
    missing = [tool for tool in SAMBA_TOOLS if samba.which(tool) is None]
    if missing or not samba.smb_conf.is_file():
        raise BrokerError(REFUSED, f"Samba is not installed (missing: {' '.join(missing) or samba.smb_conf})")
    if not smbd_running(samba):
        raise BrokerError(
            REFUSED,
            "smbd is not running; this broker never starts it, since another SMB server may own port 445 on purpose. "
            "Start it with systemctl start smbd and try again",
        )
    if _command(samba, ["testparm", "-s", str(samba.smb_conf)], check=False).returncode != 0:
        raise BrokerError(REFUSED, f"the existing Samba configuration does not validate (testparm -s {samba.smb_conf}); it is left as it is")

    if "active directory domain controller" in _parameter(samba, "server role"):
        raise BrokerError(REFUSED, "this Samba is an Active Directory domain controller; its configuration is left as it is")
    if "registry" in _parameter(samba, "config backend"):
        raise BrokerError(REFUSED, "this Samba keeps its configuration in the registry (config backend = registry); it is left as it is")
    passdb = _parameter(samba, "passdb backend")
    if not passdb.startswith("tdbsam"):
        raise BrokerError(REFUSED, f"this Samba keeps its accounts in '{passdb}', not tdbsam; no account is added to it")


@contextmanager
def _locked(samba: Samba) -> Generator[None]:
    samba.lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(samba.lock_file, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _ensure_folder(folder: Path) -> None:
    if folder.is_dir():
        return
    _ensure_folder(folder.parent)
    folder.mkdir(exist_ok=True)
    os.chmod(folder, FOLDER_MODE)


def _write(samba: Samba, path: Path, text: str, *, mode: int, uid: int, gid: int) -> None:
    _ensure_folder(path.parent)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        samba.chown(temporary, uid, gid)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


@dataclass(slots=True)
class _Snapshot:
    smb_conf: str
    smb_conf_mode: int
    smb_conf_owner: tuple[int, int]
    shares_conf: str | None


def _snapshot(samba: Samba) -> _Snapshot:
    status = samba.smb_conf.stat()
    return _Snapshot(
        smb_conf=samba.smb_conf.read_text(),
        smb_conf_mode=status.st_mode & 0o7777,
        smb_conf_owner=(status.st_uid, status.st_gid),
        shares_conf=samba.shares_conf.read_text() if samba.shares_conf.is_file() else None,
    )


def _write_smb_conf(samba: Samba, snapshot: _Snapshot, text: str) -> None:
    uid, gid = snapshot.smb_conf_owner
    _write(samba, samba.smb_conf, text, mode=snapshot.smb_conf_mode, uid=uid, gid=gid)


def _write_shares(samba: Samba, sections: Mapping[str, Mapping[str, str]]) -> None:
    _write(samba, samba.shares_conf, render_sections(sections), mode=SHARES_CONF_MODE, uid=0, gid=_service_account(samba).pw_gid)


def _restore(samba: Samba, snapshot: _Snapshot) -> None:
    if samba.smb_conf.read_text() != snapshot.smb_conf:
        _write_smb_conf(samba, snapshot, snapshot.smb_conf)
    if snapshot.shares_conf is None:
        samba.shares_conf.unlink(missing_ok=True)
    elif not samba.shares_conf.is_file() or samba.shares_conf.read_text() != snapshot.shares_conf:
        _write(samba, samba.shares_conf, snapshot.shares_conf, mode=SHARES_CONF_MODE, uid=0, gid=_service_account(samba).pw_gid)


def _with_include(samba: Samba, text: str) -> str:
    if samba.include_line in text.splitlines():
        return text
    return text + ("" if not text or text.endswith("\n") else "\n") + samba.include_line + "\n"


def _without_include(samba: Samba, text: str) -> str:
    return "".join(line for line in text.splitlines(keepends=True) if line.rstrip("\r\n") != samba.include_line)


def _account_comment(samba: Samba, user: str) -> str | None:
    entry = _command(samba, ["getent", "passwd", user], check=False)
    if entry.returncode != 0:
        return None
    fields = entry.stdout.strip().split(":")
    return fields[4] if len(fields) > 4 else ""


def _samba_account_state(samba: Samba, user: str) -> bool | None:
    if samba.which("pdbedit") is None:
        return False
    done = _command(samba, ["pdbedit", "-L", "-u", user], check=False)
    if done.returncode == 0:
        return True
    if "username not found" in f"{done.stdout}\n{done.stderr}".lower():
        return False
    return None


def _reason(done: subprocess.CompletedProcess[str]) -> str:
    lines = [line.strip() for line in (done.stderr or done.stdout or "").splitlines() if line.strip()]
    return lines[-1] if lines else f"exit status {done.returncode}"


def _remove_samba_account(samba: Samba, user: str) -> str | None:
    problems = []
    for argv in (["pdbedit", "-x", "-u", user], ["smbpasswd", "-x", user]):
        if samba.which(argv[0]) is None:
            continue
        done = _command(samba, argv, check=False)
        if done.returncode == 0 or _samba_account_state(samba, user) is False:
            return None
        problems.append(f"{argv[0]}: {_reason(done)}")
    return "; ".join(problems) or "neither pdbedit nor smbpasswd is installed"


def _remove_account(samba: Samba, user: str) -> bool:
    removed = False
    state = _samba_account_state(samba, user)
    if state is not False:
        problem = _remove_samba_account(samba, user)
        if problem:
            raise BrokerError(
                FAILED,
                f"the Samba account {user} could not be removed ({problem}); its system account is kept until it is",
            )
        removed = True
    if _account_comment(samba, user) in OUR_ACCOUNT_COMMENTS:
        _command(samba, ["userdel", user])
        removed = True
    return removed


def _ensure_system_account(samba: Samba, user: str) -> bool:
    comment = _account_comment(samba, user)
    if comment is not None and comment not in OUR_ACCOUNT_COMMENTS:
        raise BrokerError(REFUSED, f"a system account named {user} already exists and is not one AltaStor Backup made")
    if comment is not None:
        return False

    _command(
        samba,
        [
            "useradd", "--system", "--no-create-home", "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin",
            "--no-user-group", "--gid", "nogroup", "--comment", ACCOUNT_COMMENT, user,
        ],
    )
    return True


def _set_samba_password(samba: Samba, user: str, password: str) -> None:
    _command(samba, ["smbpasswd", "-s", "-a", user], stdin=f"{password}\n{password}\n")
    _command(samba, ["smbpasswd", "-e", user])


def _reload(samba: Samba) -> None:
    _command(samba, ["smbcontrol", "smbd", "reload-config"])
    if not smbd_running(samba):
        raise BrokerError(FAILED, "smbd stopped after reloading its configuration")


def add_share(samba: Samba, arguments: Mapping[str, Any]) -> dict[str, Any]:
    request = _arguments(arguments, ADD_FIELDS, ADD_OPTIONS)
    share = _check_name(request["share"], SHARE_PATTERN, "share name", "abr-xxxxxxxx$")
    user = _check_name(request["user"], USER_PATTERN, "account name", "abr-smb-xxxxxxxx")
    password = _check_name(request["password"], PASSWORD_PATTERN, "password", "32 to 128 letters and digits")
    protected = _flag(request.get("protected", "no"), "protected")
    folder, group = _check_folder(samba, request["path"])

    with _locked(samba):
        _preflight(samba)
        sections = _our_sections(samba)
        if share in sections:
            raise BrokerError(REFUSED, f"{share} is already one of the shares of AltaStor Backup")
        for name, values in sections.items():
            if values.get("path") == str(folder):
                raise BrokerError(REFUSED, f"{folder} is already shared as {name}")
            if values.get("valid users") == user:
                raise BrokerError(REFUSED, f"the account {user} already belongs to the share {name}")
        if share.lower() in _configured_names(samba):
            raise BrokerError(REFUSED, f"a share named {share} already exists in the Samba configuration; it is left as it is")

        snapshot = _snapshot(samba)
        created = False
        try:
            sections[share] = _section(samba, folder, user, group, protected=protected)
            _write_shares(samba, sections)
            included = _with_include(samba, snapshot.smb_conf)
            if included != snapshot.smb_conf:
                _write_smb_conf(samba, snapshot, included)
            if _command(samba, ["testparm", "-s", str(samba.smb_conf)], check=False).returncode != 0:
                raise BrokerError(FAILED, "the Samba configuration does not validate with the share added")
            if share.lower() not in _configured_names(samba):
                raise BrokerError(FAILED, "Samba does not see the share after it was added")
            created = _ensure_system_account(samba, user)
            _set_samba_password(samba, user, password)
            _reload(samba)
        except BaseException as exc:
            left = _undo_add(samba, snapshot, user if created else None)
            if isinstance(exc, BrokerError):
                undone = "the previous Samba configuration is restored" + (f", but {left}" if left else "")
                raise BrokerError(exc.code, f"{exc.message}; {undone}") from exc
            raise

    return {"share": share, "user": user, "path": str(folder), **({"protected": True} if protected else {})}


def protect_share(samba: Samba, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Move a share to the protected mode or back, and close its connections so that clients open it again in the new
    mode; the configuration is put back when Samba does not take it."""
    request = _arguments(arguments, PROTECT_FIELDS)
    share = _check_name(request["share"], SHARE_PATTERN, "share name", "abr-xxxxxxxx$")
    user = _check_name(request["user"], USER_PATTERN, "account name", "abr-smb-xxxxxxxx")
    protected = _flag(request["protected"], "protected")

    with _locked(samba):
        _preflight(samba)
        sections = _our_sections(samba)
        section = sections.get(share)
        if section is None:
            raise BrokerError(REFUSED, f"{share} is not one of the shares of AltaStor Backup")
        if section.get("valid users") != user:
            owner = section.get("valid users")
            raise BrokerError(REFUSED, f"{share} belongs to the account {owner}, not to {user}; it is left as it is")
        folder, group = _check_folder(samba, section.get("path", ""))
        wanted = _section(samba, folder, user, group, protected=protected)
        if section == wanted:
            return {"share": share, "protected": protected, "changed": False}

        snapshot = _snapshot(samba)
        try:
            sections[share] = wanted
            _write_shares(samba, sections)
            if _command(samba, ["testparm", "-s", str(samba.smb_conf)], check=False).returncode != 0:
                raise BrokerError(FAILED, f"the Samba configuration does not validate with {share} changed")
            _reload(samba)
        except BaseException as exc:
            _restore(samba, snapshot)
            if smbd_running(samba):
                _command(samba, ["smbcontrol", "smbd", "reload-config"], check=False)
            if isinstance(exc, BrokerError):
                raise BrokerError(exc.code, f"{exc.message}; the share is left as it was") from exc
            raise
        _command(samba, ["smbcontrol", "smbd", "close-share", share], check=False)

    return {"share": share, "protected": protected, "changed": True}


def _undo_add(samba: Samba, snapshot: _Snapshot, created_user: str | None) -> str | None:
    _restore(samba, snapshot)
    left = None
    if created_user is not None:
        try:
            _remove_account(samba, created_user)
        except BrokerError as exc:
            left = f"the account made for the share is left: {exc.message}"
            print(f"the rollback is incomplete: {left}", file=sys.stderr, flush=True)
    if smbd_running(samba):
        _command(samba, ["smbcontrol", "smbd", "reload-config"], check=False)
    return left


def remove_share(samba: Samba, arguments: Mapping[str, Any]) -> dict[str, Any]:
    request = _arguments(arguments, REMOVE_FIELDS)
    share = _check_name(request["share"], SHARE_PATTERN, "share name", "abr-xxxxxxxx$")
    user = _check_name(request["user"], USER_PATTERN, "account name", "abr-smb-xxxxxxxx")

    with _locked(samba):
        sections = _our_sections(samba)
        section = sections.pop(share, None)
        if section is not None and section.get("valid users") != user:
            raise BrokerError(REFUSED, f"{share} belongs to the account {section.get('valid users')}, not to {user}; it is left as it is")
        others = [name for name, values in sections.items() if values.get("valid users") == user]
        if others:
            raise BrokerError(REFUSED, f"the account {user} also belongs to the share {others[0]}; it is left as it is")
        comment = _account_comment(samba, user)
        if comment is not None and comment not in OUR_ACCOUNT_COMMENTS:
            raise BrokerError(REFUSED, f"the system account {user} is not one AltaStor Backup made; it is left as it is")

        reloaded = False
        if section is not None:
            snapshot = _snapshot(samba)
            try:
                if sections:
                    _write_shares(samba, sections)
                else:
                    samba.shares_conf.unlink(missing_ok=True)
                    _write_smb_conf(samba, snapshot, _without_include(samba, snapshot.smb_conf))
                if smbd_running(samba):
                    _reload(samba)
                    reloaded = True
            except BaseException as exc:
                _restore(samba, snapshot)
                if isinstance(exc, BrokerError):
                    raise BrokerError(exc.code, f"{exc.message}; the share is kept") from exc
                raise
        account_error = None
        try:
            removed_account = _remove_account(samba, user)
        except BrokerError as exc:
            removed_account, account_error = False, exc.message
            print(f"{share} is removed, but {account_error}", file=sys.stderr, flush=True)

    return {
        "share": share,
        "user": user,
        "removed_share": section is not None,
        "removed_account": removed_account,
        "account_error": account_error,
        "reloaded": reloaded,
    }


def include_shares(samba: Samba, arguments: Mapping[str, Any]) -> dict[str, Any]:
    _arguments(arguments, ())

    with _locked(samba):
        _preflight(samba)
        shares = sorted(_our_sections(samba))
        if not shares:
            return {"included": False, "shares": []}
        snapshot = _snapshot(samba)
        included = _with_include(samba, snapshot.smb_conf)
        if included == snapshot.smb_conf:
            return {"included": False, "shares": shares}

        try:
            _write_smb_conf(samba, snapshot, included)
            if _command(samba, ["testparm", "-s", str(samba.smb_conf)], check=False).returncode != 0:
                raise BrokerError(FAILED, f"the Samba configuration does not validate with the line {samba.include_line}")
            _reload(samba)
        except BaseException as exc:
            _restore(samba, snapshot)
            if isinstance(exc, BrokerError):
                raise BrokerError(exc.code, f"{exc.message}; the previous Samba configuration is restored") from exc
            raise

    return {"included": True, "shares": shares}


def _listed_account_names(samba: Samba) -> set[str]:
    names = set()
    commands = [["getent", "passwd"]] + ([["pdbedit", "-L"]] if samba.which("pdbedit") is not None else [])
    for argv in commands:
        for line in _command(samba, argv, check=False).stdout.splitlines():
            name = line.split(":", 1)[0].strip()
            if USER_PATTERN.fullmatch(name):
                names.add(name)
    return names


def _acl_entries(path: Path, name: str) -> list[tuple[int, int, int]] | None:
    try:
        blob = os.getxattr(path, name, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in (errno.ENODATA, errno.EOPNOTSUPP, errno.ENOTSUP):
            return None
        raise
    if len(blob) < ACL_HEADER.size or (len(blob) - ACL_HEADER.size) % ACL_ENTRY.size or ACL_HEADER.unpack_from(blob)[0] != ACL_VERSION:
        raise OSError(errno.EINVAL, "an ACL in a form this broker does not read")
    return [ACL_ENTRY.unpack_from(blob, offset) for offset in range(ACL_HEADER.size, len(blob), ACL_ENTRY.size)]


def _without_user(entries: list[tuple[int, int, int]], uid: int, widest: int) -> list[tuple[int, int, int]]:
    kept = [entry for entry in entries if (entry[0], entry[2]) != (ACL_USER, uid)]
    if not any(tag in (ACL_USER, ACL_GROUP) for tag, _perm, _ident in kept):
        mask = next((perm for tag, perm, _ident in kept if tag == ACL_MASK), 0o7)
        return [
            (tag, perm & mask & widest if tag == ACL_GROUP_OBJ else perm, ident)
            for tag, perm, ident in kept
            if tag != ACL_MASK
        ]
    group_class = 0
    for tag, perm, _ident in kept:
        if tag in (ACL_USER, ACL_GROUP_OBJ, ACL_GROUP):
            group_class |= perm
    return [(tag, group_class & widest if tag == ACL_MASK else perm, ident) for tag, perm, ident in kept]


def _drop_acl_entries(path: Path, uid: int, widest: int, *, folder: bool) -> None:
    for name, limit in ((ACL_ACCESS, widest), *(((ACL_DEFAULT, READ_EXECUTE),) if folder else ())):
        entries = _acl_entries(path, name)
        if entries is None or not any((tag, ident) == (ACL_USER, uid) for tag, _perm, ident in entries):
            continue
        kept = _without_user(entries, uid, limit)
        if name == ACL_DEFAULT and not any(tag in (ACL_USER, ACL_GROUP) for tag, _perm, _ident in kept):
            os.removexattr(path, name, follow_symlinks=False)
        else:
            blob = ACL_HEADER.pack(ACL_VERSION) + b"".join(ACL_ENTRY.pack(*entry) for entry in kept)
            os.setxattr(path, name, blob, follow_symlinks=False)


def _raise(exc: OSError) -> None:
    raise exc


def _tree(top: Path) -> Generator[tuple[Path, bool], None, None]:
    yield top, True
    for folder, folders, files in os.walk(top, onerror=_raise, followlinks=False):
        for name in [*folders, *files]:
            item = Path(folder) / name
            try:
                mode = os.lstat(item).st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISLNK(mode):
                yield item, stat.S_ISDIR(mode)


def _by_hand(user: str, path: str) -> str:
    return (
        f"remove them with setfacl -R -x u:{user},d:u:{user} {path} and setfacl -x u:{user} on each folder above it, "
        f"then the account with userdel {user}"
    )


def _release_entries(user: str, folders: list[str]) -> str | None:
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        return None
    for path in folders:
        top = Path(path)
        try:
            if top.is_dir() and not top.is_symlink():
                for item, folder in _tree(top):
                    _drop_acl_entries(item, uid, READ_EXECUTE if folder else READ_ONLY, folder=folder)
            for parent in top.parents:
                if parent.is_dir():
                    _drop_acl_entries(parent, uid, ALL_RIGHTS, folder=False)
        except OSError as exc:
            return (
                f"{user} is kept as a system account without Samba access, since its ACL entries on {path} could not "
                f"be removed ({exc.filename or path}: {exc.strerror or exc}); {_by_hand(user, path)}"
            )
    return None


def _keep_without_samba(samba: Samba, user: str, left: str) -> str:
    if _samba_account_state(samba, user) is not False:
        problem = _remove_samba_account(samba, user)
        if problem:
            left = f"{left}; its Samba account could not be removed either ({problem})"
    if _account_comment(samba, user) != ACL_LEFT_COMMENT:
        _command(samba, ["usermod", "--comment", ACL_LEFT_COMMENT, user], check=False)
    return left


def _remove_our_accounts(samba: Samba, folders: Mapping[str, list[str]]) -> dict[str, list[str]]:
    outcome: dict[str, list[str]] = {"removed": [], "kept": [], "problems": []}
    for user in sorted(_listed_account_names(samba)):
        comment = _account_comment(samba, user)
        if comment is not None and comment not in OUR_ACCOUNT_COMMENTS:
            outcome["kept"].append(user)
            continue
        try:
            if comment == ACL_LEFT_COMMENT and not folders.get(user):
                outcome["problems"].append(
                    f"{user} is kept as a system account: an earlier removal left its ACL entries on the folder of its "
                    f"share, which is no longer listed; {_by_hand(user, '<the folder>')}"
                )
                continue
            left = _release_entries(user, folders.get(user, []))
            if left is None:
                if _remove_account(samba, user):
                    outcome["removed"].append(user)
                continue
            outcome["problems"].append(_keep_without_samba(samba, user, left))
        except (BrokerError, OSError) as exc:
            outcome["problems"].append(f"{user}: {getattr(exc, 'message', exc)}")
    return outcome


def close_shares(samba: Samba) -> dict[str, Any]:
    with _locked(samba):
        has_file = samba.shares_conf.is_file()
        has_include = samba.smb_conf.is_file() and samba.include_line in samba.smb_conf.read_text().splitlines()
        sections = _our_sections(samba) if has_file else {}
        reload_error = None
        if has_file or has_include:
            if has_include:
                snapshot = _snapshot(samba)
                _write_smb_conf(samba, snapshot, _without_include(samba, snapshot.smb_conf))
            samba.shares_conf.unlink(missing_ok=True)
            if samba.which("smbcontrol") is not None and smbd_running(samba):
                try:
                    _reload(samba)
                except BrokerError as exc:
                    reload_error = exc.message
                for share in sorted(sections):
                    _command(samba, ["smbcontrol", "smbd", "close-share", share], check=False)
        folders: dict[str, list[str]] = {}
        for values in sections.values():
            if values.get("valid users") and values.get("path"):
                folders.setdefault(values["valid users"], []).append(values["path"])
        try:
            accounts = _remove_our_accounts(samba, folders)
        except (BrokerError, OSError) as exc:
            accounts = {"removed": [], "kept": [], "problems": [f"the accounts could not be listed: {getattr(exc, 'message', exc)}"]}
    return {"closed": has_file or has_include, "shares": sorted(sections), "reload_error": reload_error, "accounts": accounts}


def close_from_command_line(samba: Samba) -> int:
    if os.geteuid() != 0:
        print("shares_broker: --close-shares must run as root", file=sys.stderr)
        return CLOSE_FAILED
    try:
        result = close_shares(samba)
    except (BrokerError, OSError) as exc:
        print(f"shares_broker: the shares could not be closed: {getattr(exc, 'message', exc)}", file=sys.stderr)
        return CLOSE_FAILED

    accounts = result["accounts"]
    if result["closed"]:
        print(f"Closed the AltaStor Backup shares ({', '.join(result['shares']) or 'none listed'}).")
    else:
        print("No AltaStor Backup shares to close.")
    if accounts["removed"]:
        print(f"Removed the accounts of AltaStor Backup: {', '.join(accounts['removed'])}.")
    if accounts["kept"]:
        print(f"Kept {', '.join(accounts['kept'])}: not made by AltaStor Backup.")
    for problem in accounts["problems"]:
        print(f"shares_broker: {problem}", file=sys.stderr)
    if result["reload_error"]:
        print(f"shares_broker: smbd did not reload its configuration ({result['reload_error']}); restart smbd to stop serving them", file=sys.stderr)
        return CLOSED_WITHOUT_RELOAD
    if accounts["problems"]:
        return ACCOUNTS_LEFT
    return CLOSED


def operations(samba: Samba) -> dict[str, Operation]:
    return {
        "add-share": lambda arguments: add_share(samba, arguments),
        "remove-share": lambda arguments: remove_share(samba, arguments),
        "include-shares": lambda arguments: include_shares(samba, arguments),
        "protect-share": lambda arguments: protect_share(samba, arguments),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = broker_core.argument_parser(DESCRIPTION)
    parser.add_argument(
        "--close-shares",
        action="store_true",
        help="as root from the command line, without the socket: close every share of AltaStor Backup and remove the abr-smb-* accounts it made",
    )
    parser.add_argument(
        "--state-folder",
        action="append",
        default=[],
        metavar="FOLDER",
        help=f"another folder that holds the server's own state, refused like {STATE_FOLDER} with every folder above it; may be given more than once",
    )
    options = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    os.umask(0o077)
    samba = Samba(options.service_user, state_folders=(STATE_FOLDER, *options.state_folder))
    if options.close_shares:
        return close_from_command_line(samba)
    return broker_core.serve(operations(samba), service_user=options.service_user)


if __name__ == "__main__":
    sys.exit(main())
