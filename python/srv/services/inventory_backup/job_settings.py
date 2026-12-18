# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The settings of an inventory-backup job, apart from running it: what the job records, views and edits need.

This module imports nothing of the server's catalog or engine, so that the engine's job modules can import it at the
top without closing an import cycle.
What reads the catalog (the inventory, the repositories, the sessions) is in job.py.
"""

from __future__ import annotations

import base64
from typing import Any, Callable

from python.srv.services.api_errors import api_error

from . import sealing

JOB_TYPE = "inventory-backup"
TASK_TYPE = "inventory-backup"
WORKER_MODE = "inventory-backup"
DEFAULT_SCHEDULE = {"type": "daily", "time": "02:00"}
DEFAULT_KEEP = 14
MAX_KEEP = 3650
# What abr job edit may change on an inventory-backup job; the inventory is chosen when the job is made
EDITABLE_FIELDS = frozenset(
    {
        "name",
        "schedule",
        "enabled",
        "description",
        "repo",
        "repo_id",
        "repos",
        "repo_ids",
        "password",
        "keep",
        "recovery_key",
    }
)


def is_inventory_backup_job(job: dict[str, Any] | None) -> bool:
    return isinstance(job, dict) and str(job.get("job_type") or "") == JOB_TYPE


def is_inventory_backup_task(task: dict[str, Any]) -> bool:
    return str(task.get("task_type") or "") == TASK_TYPE


def settings_of(job: dict[str, Any]) -> dict[str, Any]:
    settings = job.get("inventory_backup")
    return settings if isinstance(settings, dict) else {}


def normalize_inventory_backup_fields(item: dict[str, Any], repository_name: Callable[[str], str]) -> None:
    """The settings of an inventory-backup job: its repositories, password, count and recovery key's public half.

    repository_name gives a repository's current name, or an empty text for one that is gone.
    """
    settings = settings_of(item)
    ids = [str(value) for value in settings.get("repository_ids") or [] if str(value or "").strip()]
    stored_names = [str(value or "") for value in settings.get("repository_names") or []]
    try:
        keep = int(settings.get("keep") or DEFAULT_KEEP)
    except (TypeError, ValueError):
        keep = DEFAULT_KEEP
    item["inventory_backup"] = {
        "repository_ids": ids,
        "repository_names": [
            repository_name(value) or (stored_names[index] if index < len(stored_names) else "")
            for index, value in enumerate(ids)
        ],
        "encryption_key": str(settings.get("encryption_key") or ""),
        "keep": max(1, keep),
        "recovery_public": str(settings.get("recovery_public") or ""),
        "last_results": [entry for entry in settings.get("last_results") or [] if isinstance(entry, dict)],
    }
    item["repo_id"] = ids[0] if ids else ""
    item["repo_name"] = item["inventory_backup"]["repository_names"][0] if ids else ""


def inventory_backup_view(job: dict[str, Any]) -> dict[str, Any]:
    settings = settings_of(job)
    ids = [str(value) for value in settings.get("repository_ids") or []]
    names = list(settings.get("repository_names") or [])
    return {
        "inventory": {"id": job.get("inventory_id") or None, "name": job.get("inventory_name") or None},
        "repositories": [
            {"id": repository_id, "name": names[index] if index < len(names) else None}
            for index, repository_id in enumerate(ids)
        ],
        "password_set": bool(settings.get("encryption_key")),
        "recovery_key": bool(settings.get("recovery_public")),
        "keep": settings.get("keep") or DEFAULT_KEEP,
        "last_results": [entry for entry in settings.get("last_results") or [] if isinstance(entry, dict)],
    }


def apply_settings(
    job: dict[str, Any],
    payload: dict[str, Any],
    repositories: list[dict[str, Any]] | None,
    *,
    creating: bool,
    min_password_length: int,
) -> tuple[bool, str | None]:
    """Take the repositories (resolved by the caller, None when the request names none), the password, the count and
    the recovery key option of a request into the job.

    Answers whether any changed, and the recovery key when this request made one: it is shown once and kept nowhere.
    """
    settings = dict(settings_of(job))
    changed = False
    shown: str | None = None
    if repositories is not None:
        if not repositories:
            raise api_error(422, "invalid_job", "An inventory-backup job needs at least one repository")
        settings["repository_ids"] = [str(repository["id"]) for repository in repositories]
        settings["repository_names"] = [str(repository.get("name") or "") for repository in repositories]
        changed = True
    password = payload.get("password")
    if password is not None:
        if not isinstance(password, str) or len(password) < min_password_length:
            raise api_error(
                422,
                "invalid_job",
                f"The password of the inventory backups must be at least {min_password_length} characters: it "
                "protects the cluster's keys and secrets in them",
            )
        settings["encryption_key"] = password
        changed = True
    if payload.get("keep") is not None:
        try:
            keep = int(payload["keep"])
        except (TypeError, ValueError):
            keep = 0
        if not 1 <= keep <= MAX_KEEP:
            raise api_error(422, "invalid_job", f"keep is the number of backups to keep, from 1 to {MAX_KEEP}")
        settings["keep"] = keep
        changed = True
    elif creating:
        settings["keep"] = DEFAULT_KEEP
    option = payload.get("recovery_key")
    if option is not None:
        if not isinstance(option, bool):
            raise api_error(
                422, "invalid_job", "recovery_key is true to make a recovery key, or false to stop using one"
            )
        if option:
            shown, public = sealing.new_recovery_key()
            settings["recovery_public"] = base64.b64encode(public).decode("ascii")
        else:
            settings["recovery_public"] = ""
        changed = True
    if creating and not settings.get("repository_ids"):
        raise api_error(422, "invalid_job", "An inventory-backup job needs at least one repository (--repo)")
    if creating and not settings.get("encryption_key"):
        raise api_error(422, "invalid_job", "An inventory-backup job needs the password its backups are encrypted with")
    job["inventory_backup"] = settings
    return changed, shown
