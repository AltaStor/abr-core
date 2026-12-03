# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Locked backup sessions in SMB repositories.

An SMB repository with a host account is in lock mode: Hyper-V hosts and Proxmox VE nodes get only the host account,
which has Change on the share and Read on the repository, and the core account opens each session for it while the
backup runs and locks the session once the backup is written.
A repository with one account works as before, its sessions open to the hosts.
"""

from __future__ import annotations

from typing import Any

from ..core.share_accounts import HOST_PASSWORD, HOST_USERNAME, account_parts, core_account, host_account
from .api_errors import ApiError, api_error

HOST_ACCOUNT_HINT = "abr repo edit --host-user --host-password"


def _metadata(record: dict[str, Any]) -> dict[str, Any]:
    metadata = record.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _is_smb(record: dict[str, Any]) -> bool:
    return str(record.get("type") or "").strip().lower() == "smb"


def _is_own_share(record: dict[str, Any]) -> bool:
    return bool(_metadata(record).get("support_hyperv"))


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
    if _is_own_share(record):
        account = str(metadata.get("username") or "").strip() or None
        return {
            "enabled": False,
            "hosts_account": account,
            "message": f"Backup sessions are not locked: the hosts open this server's share as {account}, which may "
            "change and delete every backup in it",
        }
    host_name, _ = host_account(record)
    if host_name:
        return {
            "enabled": True,
            "hosts_account": host_name,
            "message": f"Backup sessions are locked after each backup: the hosts open the share as {host_name}, which "
            "keeps only Read on the backups written before",
        }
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
