# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The two accounts of an SMB repository.

The core account (username and password) is the one this server mounts the share with and works on the backups with.
The host account (host_username and host_password) is optional: when it is set, it is the only account Hyper-V hosts
and Proxmox VE nodes get, and the core locks each backup session against it once the backup is written.
A repository without a host account gives the hosts its one account, as before.
"""

from __future__ import annotations

from typing import Any

HOST_USERNAME = "host_username"
HOST_PASSWORD = "host_password"


def account_parts(account: str) -> tuple[str, str]:
    """User and domain of user, DOMAIN\\user or user@domain, as written; an empty domain when it names none."""
    text = str(account or "").strip()
    if "\\" in text:
        domain, _, user = text.partition("\\")
    elif "@" in text:
        user, _, domain = text.partition("@")
    else:
        user, domain = text, ""
    return user.strip(), domain.strip()


def _metadata(repository: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(repository, dict):
        return {}
    metadata = repository.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _field(repository: dict[str, Any] | None, name: str) -> Any:
    if not isinstance(repository, dict):
        return None
    return repository.get(name) or _metadata(repository).get(name)


def core_account(repository: dict[str, Any] | None) -> tuple[str, Any]:
    """The account this server opens the share with, and its stored password."""
    return str(_field(repository, "username") or "").strip(), _field(repository, "password")


def host_account(repository: dict[str, Any] | None) -> tuple[str, Any]:
    """The repository's own account for the hosts, and its stored password; an empty name when it has none."""
    return str(_metadata(repository).get(HOST_USERNAME) or "").strip(), _metadata(repository).get(HOST_PASSWORD)


def has_host_account(repository: dict[str, Any] | None) -> bool:
    return str((repository or {}).get("type") or "").strip().lower() == "smb" and bool(host_account(repository)[0])


def hosts_account(repository: dict[str, Any] | None) -> tuple[str, Any]:
    """The account Hyper-V hosts and PVE nodes open the repository's share with: the host account when the repository
    has one, otherwise its one account; an empty name when it has none."""
    return host_account(repository) if has_host_account(repository) else core_account(repository)


def missing_hosts_account(repository: dict[str, Any] | None) -> str | None:
    """Why the hosts cannot open an SMB repository's share: it has no account for them, and they are given no other.
    None when they can, and for other repositories."""
    if str((repository or {}).get("type") or "").strip().lower() != "smb" or hosts_account(repository)[0]:
        return None
    name = str((repository or {}).get("name") or (repository or {}).get("id") or "")
    return (
        f"Repository {name} has no account for the Hyper-V hosts and Proxmox VE nodes to open its share with, and "
        f'they are given no other: give it one with abr repo edit --name "{name}" --username --password'
    )
