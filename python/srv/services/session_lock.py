# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Locked backup sessions in SMB repositories.

An SMB repository with a host account is in lock mode: Hyper-V hosts and Proxmox VE nodes get only the host account,
which has Change on the share and Read on the repository, and the core account opens each session for it while the
backup runs and locks the session once the backup is written.
A share of this server in protected mode is in lock mode too: the hosts get its share account, and this server opens
and locks the sessions with POSIX ACLs on the folder.
A repository with one account works as before, its sessions open to the hosts.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from ..core.credential_encryption import decrypt_secret, is_encrypted
from ..core.mongo_db_wrapper import BACKUPS, CATALOG_LOCK, REPOSITORIES, catalog_records, persist_backup
from ..core.server_defaults import env_int
from ..core.share_accounts import (
    HOST_PASSWORD,
    HOST_USERNAME,
    account_parts,
    core_account,
    has_host_account,
    host_account,
)
from ..core.utils import utc_now
from . import posix_acl, smb_acl
from .api_errors import ApiError, api_error

LOGGER = logging.getLogger(__name__)

HOST_ACCOUNT_HINT = "abr repo edit --host-user --host-password"


def _metadata(record: dict[str, Any]) -> dict[str, Any]:
    metadata = record.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _is_smb(record: dict[str, Any]) -> bool:
    return str(record.get("type") or "").strip().lower() == "smb"


def _is_own_share(record: dict[str, Any]) -> bool:
    return bool(_metadata(record).get("support_hyperv"))


def _is_protected_share(record: dict[str, Any]) -> bool:
    return _is_own_share(record) and bool(_metadata(record).get("share_protected"))


def _split_account(account: str) -> tuple[str, str]:
    user, domain = account_parts(account)
    return user.lower(), domain.lower()


def same_account(first: str, second: str) -> bool:
    """Whether two account names may well be one account: the same user, and a domain missing on one side or naming the
    same domain, as CORP and corp.example.com do."""
    first_user, first_domain = _split_account(first)
    second_user, second_domain = _split_account(second)
    if not first_user or first_user != second_user:
        return False
    if not first_domain or not second_domain:
        return True
    return first_domain.split(".")[0] == second_domain.split(".")[0]


def _refuse(message: str, **details: Any) -> ApiError:
    return api_error(422, "invalid_repository", message, **details)


def _given(payload: dict[str, Any], name: str) -> str | None:
    value = payload.get(name)
    return None if value is None else str(value)


def apply_host_account(record: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Put the payload's host account into the record's metadata, which already holds the core account it is to have.

    An empty host_username removes the host account; a host_password without a new name changes the password of the
    one there is.
    Returns whether the host account changed, and refuses a host account the repository cannot have.
    """
    metadata = _metadata(record)
    name_given = _given(payload, HOST_USERNAME)
    password_given = _given(payload, HOST_PASSWORD)
    given = name_given is not None or password_given is not None
    if given and (not _is_smb(record) or _is_own_share(record)):
        raise _refuse(
            "Only an SMB repository on another server has a host account. A local repository this server shares "
            "gives the hosts its share account"
            if _is_smb(record)
            else "Only an SMB repository has a host account",
            repository=record.get("name"),
        )
    stored_name, stored_password = host_account(record)
    changed = False
    if name_given is not None and not name_given.strip():
        if password_given:
            raise _refuse("A host password needs its host account: give host_username with host_password")
        changed = bool(stored_name)
        metadata[HOST_USERNAME] = None
        metadata[HOST_PASSWORD] = None
        metadata.pop("lock_sids", None)
        record["metadata"] = metadata
        return changed
    name = name_given.strip() if name_given is not None else stored_name
    if not name:
        if password_given:
            raise _refuse(
                "A host password needs its host account: give host_username with host_password",
                repository=record.get("name"),
            )
        return False
    if name_given is not None:
        from .repository_mounts import account_and_domain

        account_and_domain(name)
    keeps_password = name == stored_name and bool(str(stored_password or ""))
    if not password_given and not keeps_password:
        raise _refuse(
            f"The host account {name} needs its own password: give host_password with host_username; the password "
            f"of {stored_name} is not used for another account"
            if stored_name and name != stored_name
            else f"The host account {name} needs host_password with it",
            repository=record.get("name"),
        )
    core_name, core_password = core_account(record)
    if not core_name or not str(core_password or ""):
        raise _refuse(
            "A host account needs the repository's own account, which this server opens the share with and locks "
            "the backups with: give username and password too",
            repository=record.get("name"),
        )
    if same_account(name, core_name):
        raise _refuse(
            f"The host account {name} must differ from the repository's account {core_name}: the hosts get the host "
            "account, which may only change the session being written, and this server keeps the other",
            repository=record.get("name"),
        )
    if name != stored_name or password_given:
        changed = True
    metadata[HOST_USERNAME] = name
    metadata[HOST_PASSWORD] = password_given if password_given else stored_password
    record["metadata"] = metadata
    return changed


def protection_view(record: dict[str, Any]) -> dict[str, Any] | None:
    """Whether an SMB repository's backup sessions are locked against the hosts, the account the hosts use, and a
    sentence saying so."""
    if not _is_smb(record):
        return None
    metadata = _metadata(record)
    if _is_own_share(record) and not _is_protected_share(record):
        account = str(metadata.get("username") or "").strip() or None
        return {
            "enabled": False,
            "hosts_account": account,
            "message": f"Backup sessions are not locked: the hosts open this server's share as {account}, which may "
            "change and delete every backup in it. abr repo share protect on locks each session after its backup",
        }
    host_name, _ = host_account(record) if not _is_own_share(record) else core_account(record)
    if host_name:
        counts = session_counts(str(record.get("id") or ""))
        outside = outside_count(str(record.get("id") or ""))
        failed = counts["failed"] - outside
        message = (
            f"Backup sessions are locked after each backup: the hosts open the share as {host_name}, which keeps "
            "only Read on the backups written before"
        )
        if counts["pending"] or failed:
            message += (
                f". {counts['pending'] + failed} of {sum(counts.values())} sessions are not locked yet"
                + (f", {failed} after a failed attempt" if failed else "")
                + "; this server locks them in the background"
            )
        if outside:
            message += (
                f". {outside} imported {'session lies' if outside == 1 else 'sessions lie'} outside the repository's "
                f"folder and {'is' if outside == 1 else 'are'} not locked"
            )
        return {"enabled": True, "hosts_account": host_name, "sessions": counts, "message": message}
    core_name, _ = core_account(record)
    if not core_name:
        return {
            "enabled": False,
            "hosts_account": None,
            "message": "Backup sessions are not locked, and Hyper-V and Proxmox VE jobs cannot use the repository: it "
            "has no account for the hosts to open the share with. Give it one with abr repo edit --username "
            "--password",
        }
    return {
        "enabled": False,
        "hosts_account": core_name,
        "message": f"Backup sessions are not locked: the hosts open the share as {core_name}, which may change and "
        f"delete every backup in it. A host account ({HOST_ACCOUNT_HINT}) locks each session after its backup",
    }


# ---- opening and locking sessions ------------------------------------------------------------------------------------

LOCKED = "locked"
FAILED = "failed"
OUTSIDE = "outside_repository"


class SessionLockError(Exception):
    """A session folder could not be opened for the host account; the message names the folder and the cause."""


def in_lock_mode(repository: dict[str, Any] | None) -> bool:
    if not isinstance(repository, dict):
        return False
    if _is_own_share(repository):
        return _is_protected_share(repository)
    return has_host_account(repository)


def lock_account(repository: dict[str, Any] | None) -> str:
    if not in_lock_mode(repository):
        return ""
    name = core_account(repository)[0] if _is_own_share(repository) else host_account(repository)[0]
    return str(name or "").strip().casefold()


def forget_locks(repository_id: str) -> int:
    points = [
        str(point.get("id") or "")
        for point in catalog_records(BACKUPS)
        if str(point.get("repository_id") or "") == repository_id and point.get("session_lock")
    ]
    forgotten = 0
    for point_id in points:
        try:
            with CATALOG_LOCK:
                current = BACKUPS.get(point_id)
                if current is None or not current.get("session_lock"):
                    continue
                persist_backup({**current, "session_lock": None})
        except ApiError as exc:
            LOGGER.warning(
                "Repository %s: %d restore points are still recorded as locked: %s",
                repository_id,
                len(points) - forgotten,
                exc.message,
            )
            break
        forgotten += 1

    if forgotten:
        LOGGER.info("Repository %s: %d restore points no longer recorded as locked", repository_id, forgotten)
    return forgotten


def _share_account(repository: dict[str, Any]) -> str:
    return str(_metadata(repository).get("username") or "")


def _acl(repository: dict[str, Any]) -> smb_acl.Smbcacls:
    name, stored = core_account(repository)
    password = decrypt_secret(stored)
    if not isinstance(password, str) or not password or is_encrypted(password):
        raise SessionLockError(
            f"The password of {name or 'the account'} of repository {repository.get('name')} cannot be read with this "
            "server's credential key, so its sessions cannot be opened or locked"
        )
    try:
        access = smb_acl.ShareAccess.of(repository, account=name, password=password)
    except smb_acl.SmbAclError as exc:
        raise SessionLockError(str(exc)) from exc
    return smb_acl.Smbcacls(access)


def _host_access(repository: dict[str, Any]) -> tuple[str, smb_acl.ShareAccess]:
    host_name, stored = host_account(repository)
    password = decrypt_secret(stored)
    if not isinstance(password, str) or not password or is_encrypted(password):
        raise SessionLockError(f"the password of the host account {host_name} cannot be read with the credential key")
    try:
        return host_name, smb_acl.ShareAccess.of(repository, account=host_name, password=password)
    except smb_acl.SmbAclError as exc:
        raise SessionLockError(str(exc)) from exc


_SIDS: dict[tuple[str, str], tuple[str, float]] = {}
_SIDS_LOCK = threading.Lock()
SID_KEEP_SECONDS = 600


def _sid(acl: smb_acl.Smbcacls, account: str) -> str:
    """An account's SID on the repository's file server, looked up again after a while, as an account removed and
    made again under its name gets a new SID."""
    key = (acl.access.server.lower(), account.lower())
    with _SIDS_LOCK:
        known = _SIDS.get(key)
    if known and time.monotonic() - known[1] < SID_KEEP_SECONDS:
        return known[0]
    sid = acl.lookup_sid(account)
    with _SIDS_LOCK:
        _SIDS[key] = (sid, time.monotonic())
    return sid


def stored_sids(repository: dict[str, Any], sids: dict[str, str]) -> dict[str, str]:
    """The accounts' SIDs as the repository record keeps them, with the names they belong to."""
    return {
        "host_account": host_account(repository)[0],
        "host": sids["host"],
        "core_account": core_account(repository)[0],
        "core": sids["core"],
    }


def _account_sid(acl: smb_acl.Smbcacls, repository: dict[str, Any], role: str) -> str:
    """The SID of the host or core account: as the repository check stored it while the name is the same, otherwise
    looked up."""
    name = (host_account if role == "host" else core_account)(repository)[0]
    stored = _metadata(repository).get("lock_sids")
    if isinstance(stored, dict) and stored.get(f"{role}_account") == name and stored.get(role):
        return str(stored[role])
    return _sid(acl, name)


def open_task_session(repository: dict[str, Any] | None, session: Path) -> None:
    """Let the host account write into a session folder the core just made; nothing outside lock mode."""
    if not in_lock_mode(repository):
        return
    if _is_own_share(repository):
        try:
            posix_acl.open_session(session, _share_account(repository))
        except posix_acl.PosixAclError as exc:
            raise SessionLockError(
                f"The session folder {session} could not be opened for the share account "
                f"{_share_account(repository)}, so the hosts could not write the backup into it: {exc}"
            ) from exc
        return
    host_name = host_account(repository)[0]
    try:
        with _acl(repository) as acl:
            smb_acl.open_session(acl, session, _account_sid(acl, repository, "host"))
    except smb_acl.SmbAclError as exc:
        raise SessionLockError(
            f"The session folder {session} could not be opened for the host account {host_name}, so the hosts "
            f"could not write the backup into it: {exc}"
        ) from exc


def close_task_session(repository: dict[str, Any] | None, session: Path) -> None:
    if not in_lock_mode(repository) or not _is_own_share(repository):
        return
    try:
        posix_acl.close_session(session, _share_account(repository))
    except posix_acl.PosixAclError as exc:
        LOGGER.warning(
            "Could not close session %s of repository %s to the share account before its manifest: %s",
            session,
            repository.get("name"),
            exc,
        )


def lock_task_session(
    repository: dict[str, Any] | None, session: Path, *, checked: dict[str, str] | None = None
) -> dict[str, Any] | None:
    """Lock a finished session against the host account, and say how it went; None outside lock mode."""
    if not in_lock_mode(repository):
        return None
    outside = outside_problem(repository, session)
    if outside:
        LOGGER.info("Not locking session %s of repository %s: %s", session, repository.get("name"), outside)
        return {"state": FAILED, "error": outside, "reason": OUTSIDE, "failed_at": utc_now()}
    try:
        if _is_own_share(repository):
            report = posix_acl.lock_session(session, _share_account(repository))
        else:
            with _acl(repository) as acl:
                host_sid = _account_sid(acl, repository, "host")
                core_sid = _account_sid(acl, repository, "core")
                report = smb_acl.lock_session(acl, session, host_sid, core_sid)
                above = _folders_above(repository, acl, session, checked)
            if above:
                host_name = host_account(repository)[0]
                raise SessionLockError(
                    f"its files are, but the host account {host_name} could still rename or delete the folders the "
                    f"backup is found by: {'; '.join(above)}. An entry of the account or of a group it is "
                    "in (Everyone, Authenticated Users or a domain group) gives it write there: give them no more "
                    "than Read & execute on the repository's folder"
                )
    except (smb_acl.SmbAclError, posix_acl.PosixAclError, SessionLockError) as exc:
        LOGGER.warning("Could not lock session %s of repository %s: %s", session, repository.get("name"), exc)
        return {"state": FAILED, "error": str(exc), "failed_at": utc_now()}
    LOGGER.info(
        "Locked session %s of repository %s: %d items, %d changed in %.2f s",
        session,
        repository.get("name"),
        report.items,
        report.changed,
        report.seconds,
    )
    return {"state": LOCKED, "locked_at": utc_now(), "items": report.items, "seconds": round(report.seconds, 2)}


def outside_problem(repository: dict[str, Any], session: Path) -> str | None:
    root = str(repository.get("path") or "").strip()
    if not root:
        return None
    folder = Path(root).expanduser().resolve()
    try:
        Path(session).resolve().relative_to(folder)
    except ValueError:
        return (
            f"its folder {session} is outside the repository's folder {folder}, where abr backup import left it, so "
            "it is not locked: the lock would change files outside the repository. Copy the chain into the "
            "repository's folder and import it from there to have it locked"
        )
    return None


def _folders_above(
    repository: dict[str, Any], acl: smb_acl.Smbcacls, session: Path, checked: dict[str, str] | None
) -> list[str]:
    try:
        host_name, host_access = _host_access(repository)
        with smb_acl.Smbcacls(host_access) as as_host:
            return smb_acl.host_write_problems(acl, as_host, session, host_name, checked)
    except (smb_acl.SmbAclError, SessionLockError) as exc:
        raise SessionLockError(
            "its files are, but the folders above it could not be checked as the host account: " + str(exc)
        ) from exc


def host_access_problem(repository: dict[str, Any] | None, session: Path, *, writes: bool = True) -> str | None:
    """Why the hosts could not write into an open session, found by writing into it as the host account from this
    server: a password the file server refuses, a share the account may not open, a session that is not open, or a
    share permission that only lets it read. None outside lock mode and when the write works from here."""
    if not in_lock_mode(repository):
        return None
    if _is_own_share(repository):
        if not writes:
            return None
        account = _share_account(repository)
        try:
            opened = posix_acl.is_open(session, account)
        except posix_acl.PosixAclError as exc:
            LOGGER.warning("Could not find out why the hosts cannot write into %s: %s", session, exc)
            return None
        return None if opened else f"the session folder {session} is not open for the share account {account}"
    host_name, stored = host_account(repository)
    password = decrypt_secret(stored)
    if not isinstance(password, str) or not password or is_encrypted(password):
        return f"the password of the host account {host_name} cannot be read with this server's credential key"
    try:
        access = smb_acl.ShareAccess.of(repository, account=host_name, password=password)
        with smb_acl.Smbcacls(access) as as_host:
            refusal = smb_acl.write_probe(as_host, session) if writes else smb_acl.read_probe(as_host, session)
        if refusal is None or refusal.status in smb_acl.UNREACHABLE:
            return None
        if refusal.stage == "logon":
            return (
                f"the file server refuses the host account {host_name} ({refusal.status}): give the repository the "
                "account's current password with abr repo edit --host-password"
            )
        if refusal.stage == "share":
            return (
                f"the host account {host_name} may not open the share {access.unc} ({refusal.status}): give it share "
                "permission Change"
            )
        if not writes:
            return None
        with _acl(repository) as acl:
            opened = smb_acl.is_open(acl.read(session), _account_sid(acl, repository, "host"))
    except (smb_acl.SmbAclError, SessionLockError, OSError) as exc:
        LOGGER.warning("Could not find out why the hosts cannot write into %s: %s", session, exc)
        return None
    if not opened:
        return f"the session folder {session} is not open for the host account {host_name}"
    return (
        f"the host account {host_name} may not write into the open session ({refusal.status}): give it share "
        "permission Change on the share, as it may have only Read"
    )


def lock_warning(state: dict[str, Any] | None) -> str | None:
    """What a session's result says when its lock failed: the backup is kept and locked later."""
    if not isinstance(state, dict) or state.get("state") != FAILED:
        return None
    return (
        f"The backup is kept, but its session could not be locked against the hosts: {state.get('error')}. "
        f"This server tries again every {env_int('ALTASTOR_SESSION_LOCK_RETRY_MINUTES')} minutes"
    )


def lock_message(state: dict[str, Any] | None) -> str | None:
    if not isinstance(state, dict) or state.get("state") != LOCKED:
        return None
    return f"Locked the session against the hosts: {state.get('items')} items in {state.get('seconds')} s"


# ---- the background pass ---------------------------------------------------------------------------------------------


def _state(point: dict[str, Any]) -> dict[str, Any]:
    return point.get("session_lock") if isinstance(point.get("session_lock"), dict) else {}


def outside_count(repository_id: str) -> int:
    return sum(
        1
        for point in catalog_records(BACKUPS)
        if str(point.get("repository_id") or "") == repository_id and _state(point).get("reason") == OUTSIDE
    )


def session_counts(repository_id: str) -> dict[str, int]:
    """How many sessions of a repository's restore points are locked, waiting for their first lock, and failed."""
    counts = {"locked": 0, "pending": 0, "failed": 0}
    for point in catalog_records(BACKUPS):
        if str(point.get("repository_id") or "") != repository_id or _point_session(point) is None:
            continue
        state = point.get("session_lock") if isinstance(point.get("session_lock"), dict) else {}
        kind = state.get("state")
        counts["locked" if kind == LOCKED else "failed" if kind == FAILED else "pending"] += 1
    return counts


def _point_session(point: dict[str, Any]) -> Path | None:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    root = str(artifact.get("backup_root") or "").strip()
    return Path(root) if root else None


def pending_points(repository_id: str) -> list[dict[str, Any]]:
    """Restore points of a repository whose session is not recorded as locked."""
    points = [
        dict(point) for point in catalog_records(BACKUPS) if str(point.get("repository_id") or "") == repository_id
    ]
    return [
        point
        for point in points
        if not (isinstance(point.get("session_lock"), dict) and point["session_lock"].get("state") == LOCKED)
        and _point_session(point) is not None
    ]


def _record(point_id: str, state: dict[str, Any]) -> None:
    with CATALOG_LOCK:
        current = BACKUPS.get(point_id)
        if current is None:
            return
        updated = dict(current)
        updated["session_lock"] = state
        persist_backup(updated)


def lock_pending_sessions(*, repository_id: str | None = None) -> dict[str, int]:
    """Lock the sessions of restore points in lock-mode repositories that are not locked yet: those whose lock failed,
    those written before the repository got its host account, and those this server wrote itself."""
    counts = {"locked": 0, "failed": 0, "missing": 0}
    for repository in [dict(record) for record in catalog_records(REPOSITORIES)]:
        if not in_lock_mode(repository) or (repository_id and str(repository.get("id")) != repository_id):
            continue
        checked: dict[str, str] = {}
        for point in pending_points(str(repository.get("id") or "")):
            session = _point_session(point)
            if session is None or not session.is_dir():
                counts["missing"] += 1
                continue
            if _state(point).get("reason") == OUTSIDE and outside_problem(repository, session):
                continue
            state = lock_task_session(repository, session, checked=checked)
            if state is None:
                continue
            _record(str(point.get("id")), state)
            counts["locked" if state["state"] == LOCKED else "failed"] += 1
    if counts["locked"] or counts["failed"]:
        LOGGER.info(
            "Session lock pass: %d sessions locked, %d failed, %d without their folder",
            counts["locked"],
            counts["failed"],
            counts["missing"],
        )
    return counts


_PASS = {"thread": None, "wake": threading.Event()}


def _keep_locking() -> None:
    while True:
        try:
            lock_pending_sessions()
        except Exception:
            LOGGER.exception("The session lock pass failed; it runs again later")
        _PASS["wake"].wait(env_int("ALTASTOR_SESSION_LOCK_RETRY_MINUTES") * 60)
        _PASS["wake"].clear()


def start_lock_pass() -> threading.Thread:
    """Lock pending sessions now and again every ALTASTOR_SESSION_LOCK_RETRY_MINUTES, in a thread of its own."""
    running = _PASS["thread"]
    if isinstance(running, threading.Thread) and running.is_alive():
        return running
    thread = threading.Thread(target=_keep_locking, name="session-lock-pass", daemon=True)
    _PASS["thread"] = thread
    thread.start()
    return thread


def request_lock_pass() -> None:
    """Run the background pass soon, for example when a repository got its host account."""
    _PASS["wake"].set()


def request_lock_pass_for(point: dict[str, Any] | None) -> bool:
    """Run the background pass soon for a restore point this server wrote itself into a lock-mode repository, such as
    a backup copy, a synthetic full or an import, so its session shows as locked within seconds. A point that already
    has a lock state does not wake it: VMware, Hyper-V and Proxmox VE backups lock their own sessions, and a lock that
    has just failed waits for the next pass."""
    if not isinstance(point, dict) or isinstance(point.get("session_lock"), dict) or _point_session(point) is None:
        return False
    if not in_lock_mode(REPOSITORIES.get(str(point.get("repository_id") or ""))):
        return False
    request_lock_pass()
    return True


# ---- the repository check --------------------------------------------------------------------------------------------

CHECK_NAME = "session_lock"


def check_share(repository: dict[str, Any]) -> dict[str, Any] | None:
    """Prove on the share that sessions can be opened and locked (smb_acl.probe_share). None outside lock mode and for
    a share of this server, which abr repo share check probes; a failed check names the first unmet expectation and
    its fix, and a passed one carries the accounts' SIDs."""
    if not in_lock_mode(repository) or _is_own_share(repository):
        return None
    try:
        host_name, host_access = _host_access(repository)
        with _acl(repository) as core, smb_acl.Smbcacls(host_access) as host:
            report = smb_acl.probe_share(core, host, host_name=host_name, core_name=core_account(repository)[0])
    except (smb_acl.SmbAclError, SessionLockError) as exc:
        return {"name": CHECK_NAME, "status": "failed", "message": f"Backup sessions cannot be locked: {exc}"}
    check = {"name": CHECK_NAME, "status": "warning" if report.left else "ok", "sids": report.sids}
    check["message"] = (
        f"A probe session was opened for {host_name}, written by it, locked and refused every change it then tried"
        + (f"; the probe folder {report.left} could not be removed: remove it by hand" if report.left else "")
    )
    return check
