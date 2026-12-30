# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What the server keeps about itself in a repository, under .abr-catalog: the repository marker and the job
definitions.

The marker names the repository, its ID and the server that added it last, so a new server adds the repository under
the ID its sessions were written with.

A server that uses the repository keeps its objects in a folder of its own, so the marker together with the names of
those objects tells every server that still writes there, also when several do.

The job definitions are the jobs, inventories and repositories of the catalog as plain JSON, together with the GFS
marks and recycle bin states of restore points, which no manifest carries. A rebuild gives the jobs it recreates
their schedules and policies from them. Every field is picked by name, so no key, credential or user name can reach
the document: whoever can read the repository can read it.

Both are metadata objects written, read and listed through the disk tool, in file and S3 repositories alike.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

from python.srv.core import task_history
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    catalog_records,
    load_system_state,
    persist_system_state,
)
from python.srv.core.storage_tool import (
    MetadataNotFound,
    StorageToolError,
    added_read_only,
    apply_repository_immutability,
    disk_tool_lists_metadata,
    extract_s3_config,
    is_abr_repository,
    is_s3_repository,
    list_repository_names,
    load_metadata,
    normalize_immutability_config,
    remove_disk_tool_backup,
    save_metadata,
)
from python.srv.core.utils import utc_now
from python.srv.services import catalog_folder, server_identity
from python.srv.services.api_errors import api_error
from python.srv.services.catalog_folder import (
    CATALOG_FOLDER,
    DEFINITIONS_PREFIX,
    MARKER_NAME,
    STAMP_FORMAT,
    catalog_path,
    no_folder,
    server_label,
)
from python.srv.services.object_holds import object_lock, refused_by_a_hold

logger = logging.getLogger(__name__)

MARKER_FORMAT = "altastor-repository"
DEFINITIONS_FORMAT = "altastor-job-definitions"
FORMAT_VERSION = 1
DEFINITIONS_KEPT = 14
# Job definitions are written at most this often after backups, and at least this often without any
WRITE_INTERVAL = timedelta(minutes=15)
DAILY_INTERVAL = timedelta(days=1)
# Another server that wrote into a repository this recently counts as using it
LIVE_WINDOW = timedelta(hours=48)
STATE_ID = "job_definitions"

# The fields of a job that go into the definitions; anything else, secrets above all, stays in the catalog
JOB_FIELDS = (
    "id",
    "name",
    "job_type",
    "inventory_id",
    "inventory_name",
    "vm_ids",
    "vm_names",
    "repo_id",
    "repo_name",
    "schedule",
    "active_full_schedule",
    "synthetic_full_schedule",
    "active_full_days",
    "synthetic_full_days",
    "verify_schedule",
    "verify_whole_chain_every",
    "retention_days",
    "retention_min_fulls",
    "gfs",
    "enabled",
    "source_job_id",
    "source_job_name",
    "source_job_ids",
    "source_job_names",
    "source_repository_ids",
    "source_repository_names",
    "copy_mode",
    "run_after_job_id",
    "run_after_job_name",
    "retry_count",
    "retry_interval_minutes",
    "copy_window",
    "created_at",
)
TASK_PARAMETER_FIELDS = ("compression_level", "encryption_enabled", "on_quiesce_failure", "vsphere_transport")
REPLICATION_FIELDS = (
    "source_job_id",
    "source_job_name",
    "source_vm_id",
    "source_vm_name",
    "target_inventory_id",
    "target_inventory_name",
    "target_host",
    "target_host_name",
    "target_datastore",
    "target_datastore_name",
    "network_map",
    "replica_name",
    "run_after_source",
)

_WRITE_LOCK = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def definitions_in_listing(metadata: Iterable[str]) -> dict[str, list[str]]:
    """The job definitions a listing of a repository's root names, newest first, by the server that wrote them."""
    return catalog_folder.definitions_in_listing(metadata, _now())


# ---- the marker ---------------------------------------------------------------------------------------------------


def read_marker(repository: dict[str, Any]) -> dict[str, Any] | None:
    """The marker of a repository, or None when it has none. Raises StorageToolError when it cannot be read."""
    folder = catalog_path(repository)
    if no_folder(repository, folder):
        return None
    try:
        text = load_metadata(repository, folder, MARKER_NAME)
    except MetadataNotFound:
        return None
    try:
        marker = json.loads(text)
    except ValueError as exc:
        raise StorageToolError(f"the repository marker is not valid JSON: {exc}") from exc
    return marker if isinstance(marker, dict) and marker.get("format") == MARKER_FORMAT else None


def write_marker(repository: dict[str, Any]) -> dict[str, Any]:
    marker = {
        "format": MARKER_FORMAT,
        "format_version": FORMAT_VERSION,
        "repository_id": repository.get("id"),
        "repository_name": repository.get("name"),
        "repository_type": repository.get("type"),
        "server_id": server_identity.server_id(),
        "server_name": server_identity.server_name(),
        "written_at": utc_now(),
    }
    save_metadata(repository, catalog_path(repository), MARKER_NAME, json.dumps(marker, indent=1), create_folder=True)
    return marker


def _catalog_usable(repository: dict[str, Any]) -> bool:
    """Whether the repository and the disk tool can hold the server's own objects. A tool too old to list metadata
    cannot, and the rebuild and the import refuse it."""
    return is_abr_repository(repository) and disk_tool_lists_metadata()


def ensure_marker(repository: dict[str, Any]) -> str | None:
    """Write the marker when the repository has none. Answers why it could not, or None."""
    if not _catalog_usable(repository):
        return None
    try:
        if read_marker(repository) is None:
            write_marker(repository)
    except StorageToolError as exc:
        return str(exc)
    return None


# ---- what a location holds, for repo add --------------------------------------------------------------------------


def inspect_location(repository: dict[str, Any]) -> dict[str, Any] | None:
    """What a location about to be added already holds: its marker, its sessions and the repository ID they were
    written under. None for a location that holds nothing of a server.

    Raises StorageToolError when the location cannot be listed.
    """
    from python.srv.services import catalog_rebuild
    from python.srv.services.engine import chain_import

    abr_path, label = chain_import._import_location(repository, "")
    # The marker is read on its own, so a folder the tool will not list still says which server uses it
    marker = read_marker(repository)
    unlisted = ""
    try:
        backups, metadata = list_repository_names(repository, abr_path, recursive=True)
    except StorageToolError as exc:
        if marker is None:
            raise
        backups, metadata, unlisted = [], [], str(exc)
    sessions = catalog_rebuild.found_sessions(abr_path, label, backups, metadata)
    servers = servers_writing(metadata, marker)
    if not sessions and marker is None and not servers:
        return None
    # The server to name: another one that still writes there, else the one of the marker
    others = [server for server in servers if _is_another_live(server)]
    _name_from_definitions(repository, others, metadata)
    marker_server = str((marker or {}).get("server_id") or "")
    shown = others[0] if others else next((item for item in servers if item["server_id"] == marker_server), {})
    found: dict[str, Any] = {
        "sessions": len(sessions),
        "vms": len({relative.split("/")[-2] for relative in sessions if "/" in relative}),
        "server_id": shown.get("server_id") or marker_server or None,
        "server_name": shown.get("server_name"),
        "repository_id": str((marker or {}).get("repository_id") or "") or None,
        "repository_name": (marker or {}).get("repository_name"),
        "last_written_at": shown.get("last_written_at"),
        "servers": servers,
    }
    if unlisted:
        found["unlisted"] = unlisted
    if sessions:
        marked = found["repository_id"]
        named = _manifest_repository_ids(repository, abr_path, list(sessions.values()), sample=marked is not None)
        if marked and named and marked not in named:
            logger.warning(
                "The marker at the location of repository %s names repository ID %s, which none of its manifests names "
                "(%s)",
                repository.get("name"),
                marked,
                ", ".join(sorted(named)),
            )
        if marked is None or (named and marked not in named):
            found["repository_id"] = next(iter(named)) if len(named) == 1 else None
    return found


# A tool that reads one manifest a call reads this many of the newest sessions to learn the repository ID
_MANIFEST_SAMPLE = 16


def _manifest_repository_ids(
    repository: dict[str, Any], abr_path: str, sessions: list[Any], *, sample: bool
) -> set[str]:
    """The repository IDs the manifests of the sessions name: of all of them in one read when the tool can, else, or
    when sample asks, of the newest few."""
    from python.srv.services import catalog_rebuild, session_manifests

    blobs = None if sample else session_manifests.fetch_repository_manifests(repository, abr_path)
    if blobs is None:
        sessions = sorted(sessions, key=lambda session: session.leaf, reverse=True)[:_MANIFEST_SAMPLE]
    catalog_rebuild.read_manifests(repository, sessions, blobs=blobs)
    return {str((session.manifest or {}).get("repository_id") or "") for session in sessions} - {""}


def servers_writing(metadata: Iterable[str], marker: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The servers that wrote into a repository, the one that wrote last first: by its marker, and by the names of
    their job definitions and configuration backups in a listing of its root.

    Each has its server ID, its host name when the marker gives it, and when it last wrote.
    A server of 26.11 and earlier leaves none of these and is not seen.
    """
    names = list(metadata)
    written: dict[str, datetime] = {}

    def wrote(server: str, moment: datetime | None) -> None:
        if server and moment and (server not in written or moment > written[server]):
            written[server] = moment

    for server, documents in definitions_in_listing(names).items():
        wrote(server, catalog_folder.definitions_time(documents[0]))
    for server, backups in catalog_folder.config_backups_in_listing(names, _now()).items():
        wrote(server, backups[0].written_at)
    marked = str((marker or {}).get("server_id") or "")
    wrote(marked, _parse_time((marker or {}).get("written_at")))
    return [
        {
            "server_id": server,
            "server_name": ((marker or {}).get("server_name") or None) if server == marked else None,
            "last_written_at": moment.isoformat(),
        }
        for server, moment in sorted(written.items(), key=lambda item: item[1], reverse=True)
    ]


def _is_another_live(server: dict[str, Any]) -> bool:
    """Whether a server is another one, and wrote within the last two days."""
    moment = _parse_time(server.get("last_written_at"))
    return server["server_id"] != server_identity.server_id() and moment is not None and _now() - moment < LIVE_WINDOW


def used_by_another_server(found: dict[str, Any]) -> bool:
    return any(_is_another_live(server) for server in found.get("servers") or [])


def other_servers_using(repository: dict[str, Any], metadata: Iterable[str]) -> list[dict[str, Any]]:
    """The other servers that wrote into a repository within the last two days, by its marker and a listing of its
    root, each with its host name when what it wrote gives one."""
    try:
        marker = read_marker(repository)
    except StorageToolError as exc:
        logger.warning("The marker of repository %s cannot be read: %s", repository.get("name"), exc)
        marker = None
    names = list(metadata)
    others = [server for server in servers_writing(names, marker) if _is_another_live(server)]
    _name_from_definitions(repository, others, names)
    return others


def _name_from_definitions(repository: dict[str, Any], servers: list[dict[str, Any]], metadata: Iterable[str]) -> None:
    """Give the servers the marker does not name their host names, from the newest job definitions of each."""
    documents = definitions_in_listing(metadata) if servers else {}
    for server in servers:
        newest = documents.get(server["server_id"])
        if server["server_name"] or not newest:
            continue
        try:
            document = load_definitions(repository, server["server_id"], newest[0])
        except StorageToolError as exc:
            logger.warning("%s of server %s cannot be read: %s", newest[0], server["server_id"], exc)
            continue
        server["server_name"] = document.get("server_name") or None


def shared_with_other_servers(repository: dict[str, Any]) -> list[str]:
    """What to tell an administrator who checks a repository that other servers write into as well."""
    if not _catalog_usable(repository):
        return []
    folder = catalog_path(repository)
    try:
        metadata = [] if no_folder(repository, folder) else list_repository_names(repository, folder)[1]
    except StorageToolError as exc:
        logger.warning("The servers that use repository %s cannot be listed: %s", repository.get("name"), exc)
        return []
    return [
        f"Server {server_label(server['server_id'], server['server_name'])} uses this repository too: it last wrote "
        f"into it at {server['last_written_at']}. Each server keeps its own backups there; a server that is gone is "
        "named for two days after its last write"
        for server in other_servers_using(repository, [f"{CATALOG_FOLDER}/{name}" for name in metadata])
    ]


def describe_location(found: dict[str, Any]) -> str:
    text = f"holds {found['sessions']} backup session(s) of {found['vms']} VM(s)"
    if found.get("server_id"):
        text += f" written by server {server_label(found['server_id'], found.get('server_name'))}"
    if found.get("repository_id"):
        text += f", repository ID {found['repository_id']}"
    return text


def adoptable_repository_id(found: dict[str, Any]) -> str | None:
    """The repository ID of what a location holds, when no repository of this catalog has it."""
    repository_id = str(found.get("repository_id") or "")
    if not repository_id or repository_id in REPOSITORIES:
        return None
    return repository_id


def refuse_a_repository_in_use(found: dict[str, Any] | None, *, force: bool) -> None:
    if force or found is None or not used_by_another_server(found):
        return
    raise api_error(
        409,
        "repository_used_by_another_server",
        f"This location {describe_location(found)}, and that server wrote into it at {found['last_written_at']}. Force "
        "the add when that server no longer uses it, or when both servers are to use the repository",
        server_id=found.get("server_id"),
        server_name=found.get("server_name"),
        last_written_at=found.get("last_written_at"),
        sessions=found.get("sessions"),
    )


def _is_new_folder(repository: dict[str, Any]) -> bool:
    """Whether a file repository is an empty folder, which holds nothing of any server."""
    if is_s3_repository(repository):
        return False
    try:
        with os.scandir(str(repository.get("path") or "")) as entries:
            return next(entries, None) is None
    except OSError:
        return False


def look_before_adding(repository: dict[str, Any], *, force: bool) -> tuple[dict[str, Any] | None, list[str]]:
    """What repo add finds at a location, and what to warn about. Refuses a location another server uses, unless
    forced."""
    if not _catalog_usable(repository) or _is_new_folder(repository):
        return None, []
    try:
        found = inspect_location(repository)
    except StorageToolError as exc:
        return None, [f"What the location already holds could not be read: {exc}. {_rebuild_advice(repository)}"]
    refuse_a_repository_in_use(found, force=force)
    warnings = []
    if found and found.get("unlisted"):
        warnings.append(
            f"The sessions at the location could not be listed: {found['unlisted']}. {_rebuild_advice(repository)}"
        )
    return found, warnings


def _rebuild_advice(repository: dict[str, Any]) -> str:
    return (
        "The repository is added; if the location holds backups, register them with: "
        f'abr repo rebuild --name "{repository.get("name")}" --dry-run'
    )


def mark_repository(repository: dict[str, Any]) -> list[str]:
    """Write the marker of a repository that was just added, which names this server as the one using it. Answers
    what to warn about."""
    if not _catalog_usable(repository):
        return []
    try:
        write_marker(repository)
    except StorageToolError as exc:
        return [f"The repository marker could not be written: {exc}"]
    return []


def found_report(found: dict[str, Any], repository: dict[str, Any]) -> dict[str, Any]:
    """What repo add says it found at the location."""
    report = {key: value for key, value in found.items() if key != "unlisted"}
    report["adopted"] = str(found.get("repository_id") or "") == str(repository.get("id") or "")
    summary = f"The location {describe_location(found)}"
    if report["adopted"]:
        summary += "; the repository takes that ID"
    if found.get("sessions"):
        summary += f'. Register its sessions with: abr repo rebuild --name "{repository.get("name")}" --dry-run'
    report["summary"] = summary
    return report


# ---- job definitions ----------------------------------------------------------------------------------------------


def _without_userinfo(value: Any) -> Any:
    """An address or URL without any user name or password written into it."""
    text = str(value or "")
    if "@" not in text:
        return value
    if "://" in text:
        parts = urlsplit(text)
        return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))
    return text.rpartition("@")[2]


def _job_definition(job: dict[str, Any]) -> dict[str, Any]:
    definition = {key: job[key] for key in JOB_FIELDS if job.get(key) is not None}
    parameters = job.get("task_parameters") if isinstance(job.get("task_parameters"), dict) else {}
    definition["task_parameters"] = {key: parameters[key] for key in TASK_PARAMETER_FIELDS if key in parameters}
    replication = job.get("replication")
    if isinstance(replication, dict):
        definition["replication"] = {key: replication[key] for key in REPLICATION_FIELDS if key in replication}
    config_backup = job.get("config_backup")
    if isinstance(config_backup, dict):
        definition["config_backup"] = {
            "repository_ids": list(config_backup.get("repository_ids") or []),
            "keep": config_backup.get("keep"),
        }
    inventory_backup = job.get("inventory_backup")
    if isinstance(inventory_backup, dict):
        definition["inventory_backup"] = {
            "repository_ids": list(inventory_backup.get("repository_ids") or []),
            "keep": inventory_backup.get("keep"),
        }
    return definition


def _inventory_definition(inventory: dict[str, Any]) -> dict[str, Any]:
    nodes = sorted(
        str(resource.get("name") or resource.get("external_id") or "")
        for resource in RESOURCES_BY_HV.get(str(inventory.get("id") or ""), {}).values()
        if str(resource.get("resource_type") or "") == "host"
    )
    metadata = inventory.get("metadata") if isinstance(inventory.get("metadata"), dict) else {}
    return {
        "id": inventory.get("id"),
        "name": inventory.get("name"),
        "kind": inventory.get("kind") or inventory.get("type"),
        "address": _without_userinfo(inventory.get("address") or inventory.get("endpoint")),
        "port": metadata.get("port"),
        "nodes": [name for name in nodes if name],
    }


def _repository_definition(repository: dict[str, Any]) -> dict[str, Any]:
    definition: dict[str, Any] = {key: repository.get(key) for key in ("id", "name", "type")}
    metadata = repository.get("metadata") if isinstance(repository.get("metadata"), dict) else {}
    if is_s3_repository(repository):
        config = extract_s3_config(repository)
        definition.update(
            {
                "bucket": config.get("bucket"),
                "prefix": config.get("prefix"),
                "endpoint_url": _without_userinfo(config.get("endpoint_url")),
                "region": config.get("region"),
                "immutability": normalize_immutability_config(config.get("immutability")),
            }
        )
        return definition
    definition["path"] = _without_userinfo(repository.get("path"))
    if str(repository.get("type") or "").lower() == "smb":
        definition.update(
            {
                "server": _without_userinfo(metadata.get("server")),
                "share": metadata.get("share"),
                # Whether the repository has a host account and a protected share, never the account itself
                "has_host_account": bool(metadata.get("host_username")),
                "share_protected": bool(metadata.get("share_protected")),
            }
        )
    return definition


def _point_states() -> list[dict[str, Any]]:
    """The GFS marks and recycle bin states of restore points, which no manifest carries, by repository and session."""
    states = []
    for point in catalog_records(BACKUPS):
        marks = point.get("gfs_marks") if isinstance(point.get("gfs_marks"), dict) else {}
        marked = sorted(tier for tier, value in marks.items() if value)
        in_bin = str(point.get("status") or "") == "deleted"
        task_id = str((point.get("origin") or {}).get("task_id") or "")
        if not task_id or not (marked or in_bin):
            continue
        state: dict[str, Any] = {"repository_id": point.get("repository_id"), "task_id": task_id}
        if marked:
            state["gfs"] = marked
        if in_bin:
            state.update({key: point.get(key) for key in ("deleted_at", "purge_after", "status_before_delete")})
        states.append(state)
    states.sort(key=lambda state: (str(state["repository_id"]), state["task_id"]))
    return states


def _is_unconfirmed(record: dict[str, Any]) -> bool:
    recovered = record.get("recovered") if isinstance(record.get("recovered"), dict) else {}
    return bool(recovered) and recovered.get("source") != "config-backup" and not recovered.get("confirmed")


def _normalized_job(job: dict[str, Any]) -> dict[str, Any]:
    """A job as the API shows it, or as it is stored when it cannot be shown: one odd record never stops the
    definitions of all the others."""
    from python.srv.services.engine import job_records

    try:
        return job_records.normalize_job_record(job)
    except Exception:  # noqa: BLE001 - whatever is wrong with the record, its settings still belong in the document
        logger.warning("The job definitions take job %s as it is stored", job.get("id"), exc_info=True)
        return dict(job)


def job_definitions() -> dict[str, Any]:
    """The job definitions of the catalog as they are now.

    Jobs a rebuild recreated and nobody confirmed yet, and inventories it left without credentials, are not the
    admin's settings and are left out, so they never stand in for the definitions of the server that had them.
    """
    from python.srv.services.engine import system_info

    jobs = [_normalized_job(job) for job in catalog_records(JOBS) if not _is_unconfirmed(job)]
    inventories = [
        inventory for inventory in catalog_records(HYPERVISORS) if str(inventory.get("status") or "") != "placeholder"
    ]
    return {
        "format": DEFINITIONS_FORMAT,
        "format_version": FORMAT_VERSION,
        "server_id": server_identity.server_id(),
        "server_name": server_identity.server_name(),
        "product_version": system_info.PRODUCT_VERSION,
        "created_at": utc_now(),
        "jobs": sorted((_job_definition(job) for job in jobs), key=lambda job: str(job.get("id"))),
        "inventories": sorted((_inventory_definition(item) for item in inventories), key=lambda item: str(item["id"])),
        "repositories": sorted(
            (_repository_definition(item) for item in catalog_records(REPOSITORIES)), key=lambda item: str(item["id"])
        ),
        "restore_points": _point_states(),
    }


def _definition_names(repository: dict[str, Any], server_id: str) -> list[str]:
    """The job definitions one server wrote into a repository, newest first."""
    folder = catalog_path(repository, server_id)
    if no_folder(repository, folder):
        return []
    _, metadata = list_repository_names(repository, folder, recursive=False)
    return sorted((name for name in metadata if name.startswith(DEFINITIONS_PREFIX)), reverse=True)


def load_definitions(repository: dict[str, Any], server_id: str, name: str) -> dict[str, Any]:
    """One document of job definitions. Raises StorageToolError when it cannot be read."""
    text = load_metadata(repository, catalog_path(repository, server_id), name, timeout=300)
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise StorageToolError(f"the job definitions {name} are not valid JSON: {exc}") from exc
    if not isinstance(document, dict) or document.get("format") != DEFINITIONS_FORMAT:
        raise StorageToolError(f"{name} holds no job definitions")
    return document


def write_job_definitions(repository: dict[str, Any], document: dict[str, Any]) -> str:
    """Store a document of job definitions, hold it as the repository holds backups, and drop the oldest beyond those
    kept. Answers its name.

    One that Object Lock still holds, by the time in its name and the retention of the repository, is not tried: it
    goes at a write after its hold. A longer hold, as from before the retention was made shorter, shows only by the
    refusal, which is no warning when the storage names the hold.
    """
    name = f"{DEFINITIONS_PREFIX}{_now().strftime(STAMP_FORMAT)}"
    folder = catalog_path(repository, str(document["server_id"]))
    save_metadata(repository, folder, name, json.dumps(document, indent=1), timeout=300, create_folder=True)
    lock = object_lock(repository)
    if lock:
        apply_repository_immutability(repository, folder, name, retention_days=int(lock["retention_days"]), timeout=300)
    _remove_definitions(
        repository, folder, _definition_names(repository, str(document["server_id"]))[DEFINITIONS_KEPT:], lock
    )
    return name


def _remove_definitions(repository: dict[str, Any], folder: str, names: list[str], lock: dict[str, Any] | None) -> None:
    now = _now()
    names_a_hold = partial(refused_by_a_hold, repository, lock, None, now=now)
    for name in names:
        written = catalog_folder.definitions_time(name)
        if lock and written and now < written + timedelta(days=int(lock["retention_days"])):
            continue
        try:
            remove_disk_tool_backup(repository, folder, name, timeout=120, quiet_failure=names_a_hold)
        except StorageToolError as exc:
            # Held under Object Lock: it goes once its retention ends
            logger.debug("Kept the job definitions %s of repository %s: %s", name, repository.get("name"), exc)


def _backups_finished_since(moment: datetime, now: datetime) -> bool:
    a_day_before = (moment - timedelta(days=1)).isoformat()
    ended_lately = [{"result.finished_at": {"$gt": a_day_before}}, {"result.finished_at": None}]
    fields = {"id": 1, "finished_at": 1, "updated_at": 1, "result.finished_at": 1, "result.point_id": 1}
    for task in task_history.candidates({"result.point_id": {"$gt": ""}, "$or": ended_lately}, fields):
        result = task.get("result") if isinstance(task.get("result"), dict) else {}
        if not result.get("point_id"):
            continue
        finished = _parse_time(task.get("finished_at") or result.get("finished_at") or task.get("updated_at"))
        if finished and moment < finished <= now:
            return True
    return False


def _abr_repositories() -> list[dict[str, Any]]:
    return [
        dict(repository)
        for repository in catalog_records(REPOSITORIES)
        if str(repository.get("type") or "").lower() in {"local", "smb", "s3"} and not added_read_only(repository)
    ]


def due_repositories(now: datetime | None = None) -> list[dict[str, Any]]:
    """The repositories whose job definitions are due: all of them after backups or a day, and new ones at once.

    A server with no job writes none, so an empty or freshly recovered catalog never pushes out the definitions of
    the server that had the jobs.
    """
    now = now or _now()
    if not any(not _is_unconfirmed(job) for job in catalog_records(JOBS)) or not disk_tool_lists_metadata():
        return []
    state = load_system_state(STATE_ID) or {}
    written = state.get("repositories") if isinstance(state.get("repositories"), dict) else {}
    last = _parse_time(state.get("written_at"))
    repositories = _abr_repositories()
    if last is None or last > now or now - last >= DAILY_INTERVAL:
        return repositories
    if now - last >= WRITE_INTERVAL and _backups_finished_since(last, now):
        return repositories
    due = []
    for repository in repositories:
        entry = written.get(str(repository.get("id")))
        if not isinstance(entry, dict):
            due.append(repository)
        elif entry.get("error"):
            tried = _parse_time(entry.get("at")) or now
            if tried > now or now - tried >= WRITE_INTERVAL:
                due.append(repository)
    return due


def write_due_job_definitions(now: datetime | None = None) -> dict[str, str | None]:
    """Write the job definitions into every repository that is due, with its marker when it has none. Answers, by
    repository ID, why a repository did not take them, or None."""
    from python.srv.services import share_mount

    if not _WRITE_LOCK.acquire(blocking=False):
        return {}
    try:
        now = now or _now()
        repositories = due_repositories(now)
        if not repositories:
            return {}
        last = _parse_time((load_system_state(STATE_ID) or {}).get("written_at"))
        if last is not None and last > now:
            logger.warning(
                "The job definitions were last written at %s, later than the server's clock (%s); they are written "
                "into every repository again",
                last.isoformat(), now.isoformat(),
            )
        document = job_definitions()
        results: dict[str, str | None] = {}
        for repository in repositories:
            repository_id = str(repository.get("id"))
            # A share or disk that is not mounted would take the object into the empty folder under its mount point
            problem = share_mount.unmounted_share_message(repository)
            if problem is None:
                try:
                    problem = ensure_marker(repository)
                    write_job_definitions(repository, document)
                except StorageToolError as exc:
                    problem = str(exc)
            results[repository_id] = problem
            if problem:
                logger.warning(
                    "Could not write the job definitions into repository %s: %s", repository.get("name"), problem
                )
        state = load_system_state(STATE_ID) or {}
        written = dict(state.get("repositories") if isinstance(state.get("repositories"), dict) else {})
        for repository_id, problem in results.items():
            written[repository_id] = {"at": now.isoformat(), "error": problem}
        everything = len(repositories) == len(_abr_repositories())
        persist_system_state(
            {
                "id": STATE_ID,
                "written_at": now.isoformat() if everything else state.get("written_at") or now.isoformat(),
                "repositories": {key: value for key, value in written.items() if key in REPOSITORIES},
            }
        )
        return results
    finally:
        _WRITE_LOCK.release()


def _written(name: str) -> datetime:
    """When a document was written, by its name; one whose name gives no time counts as the oldest."""
    return catalog_folder.definitions_time(name) or datetime.min.replace(tzinfo=timezone.utc)


class Definitions:
    """What the job definitions in a repository say, the newest word of any server on each job and inventory.

    Documents are read newest first, only as far as it takes to find what is asked for.
    """

    def __init__(self, repository: dict[str, Any], names_by_server: dict[str, list[str]]) -> None:
        self.repository = repository
        now = _now()
        self._unread = sorted(
            ((name, server) for server, names in names_by_server.items() for name in names),
            key=lambda item: (*catalog_folder.read_order(_written(item[0]), now), item[1]),
            reverse=True,
        )
        self.documents: list[dict[str, Any]] = []
        self.problems: list[str] = []

    def _documents(self) -> Iterable[dict[str, Any]]:
        yield from list(self.documents)
        while self._unread:
            name, server = self._unread.pop(0)
            try:
                document = load_definitions(self.repository, server, name)
            except StorageToolError as exc:
                self.problems.append(f"{name} of server {server} cannot be read: {exc}")
                continue
            self.documents.append(document)
            yield document

    def _find(self, section: str, record_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        for document in self._documents():
            for record in document.get(section) or []:
                if isinstance(record, dict) and str(record.get("id") or "") == record_id:
                    return record, document
        return None

    def job(self, job_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """The newest definition of a job, with the document that holds it."""
        return self._find("jobs", job_id)

    def inventory(self, inventory_id: str) -> dict[str, Any] | None:
        found = self._find("inventories", inventory_id)
        return found[0] if found else None

    def newest(self) -> dict[str, Any] | None:
        return next(iter(self._documents()), None)

    def point_states(self) -> dict[str, dict[str, Any]]:
        """The GFS marks and bin states by session, as the newest document of each server names them."""
        states: dict[str, dict[str, Any]] = {}
        seen: set[str] = set()
        for document in self._documents():
            server = str(document.get("server_id") or "")
            if server in seen:
                continue
            seen.add(server)
            for state in document.get("restore_points") or []:
                if isinstance(state, dict) and state.get("task_id"):
                    states.setdefault(str(state["task_id"]), state)
            if not any(other not in seen for _name, other in self._unread):
                break
        return states


def show_job_definitions(repository_id: str) -> dict[str, Any]:
    """The newest job definitions of every server that wrote some into a repository."""
    from python.srv.services import repository_mounts, share_mount
    from python.srv.services.engine import point_storage, repository_records

    repository = repository_records.stored_repository(record_id=repository_id)
    unmounted = None
    if repository_mounts.attempt_running(str(repository.get("id") or "")):
        unmounted = share_mount.unmounted_share_message(repository)
    if unmounted:
        raise api_error(
            409, "repository_share_not_mounted", unmounted, repository=repository.get("name"), path=repository.get("path")
        )
    point_storage._ensure_share_mounted(repository)
    try:
        folder = catalog_path(repository)
        metadata = [] if no_folder(repository, folder) else list_repository_names(repository, folder)[1]
        by_server = definitions_in_listing(f"{CATALOG_FOLDER}/{name}" for name in metadata)
        servers = []
        for server, names in sorted(by_server.items()):
            newest = load_definitions(repository, server, names[0])
            servers.append(
                {
                    "server_id": server,
                    "server_name": newest.get("server_name") or None,
                    "own": server == server_identity.server_id(),
                    "documents": len(names),
                    "newest": newest,
                }
            )
    except StorageToolError as exc:
        raise api_error(
            502,
            "repository_unreadable",
            f"The job definitions of repository {repository.get('name')} cannot be read: {exc}",
            repository_id=repository.get("id"),
        ) from exc
    servers.sort(key=lambda item: str(item["newest"].get("created_at") or ""), reverse=True)
    return {"repository_id": repository.get("id"), "repository_name": repository.get("name"), "servers": servers}
