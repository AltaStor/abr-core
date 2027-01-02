# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Back up a Proxmox VE VM with vzdump and the AltaStor backup provider.

1. Find the VM's node and configuration through the API, and make sure the node has the abr-pve-backup package.
2. Decide for each disk whether PVE should keep its dirty bitmap ("use", an incremental) or start a new one ("new", a
   full). Have the node open the repository as the run will, so that one it cannot reach fails the run before vzdump
   starts, and write the run file /run/abr/backup-<vmid>.json over SSH: the repository as the node reaches it, the
   backup name and bitmap of each disk, and the secrets.
3. Start vzdump on the abr storage with the inventory's API token, and follow the task. The provider runs
   abr-nbd-tool for each disk, which writes the backups into this session's folder of the repository.
4. Read the provider's result file, write the manifest and register the session; a failed or stopped run is
   discarded, as it is for the other platforms.

A disk can be backed up in full within an incremental session: the TPM state always is, since PVE attaches it only
for the backup, and so is a disk whose bitmap a VM restart or migration lost. Each disk's chain starts at its newest
full backup.

vzdump holds a lock per node, so abr-core starts one at a time on each node. The task runs in pvedaemon and does not
depend on abr-core: its UPID is kept with the session, so a session the server lost by a restart follows the same task
again when it runs once more.

A disk may take as long as it needs while abr-nbd-tool reports progress. The run file tells the provider how long it may
report none, and the provider ends a tool that is silent for longer.

A stop goes to the provider, which fails the backup at its next step so that vzdump's own error path cleans up (see
TaskStop). A task that ends killed all the same, by this stop's last resort or by anyone else, leaves its VM locked
with its snapshot access and fleecing images, and the node helper repairs that before the session ends.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import quote

from pymongo.errors import PyMongoError

from ...core import task_history
from ...core.credential_encryption import decrypt_secret, is_encrypted
from ...core.s3_diagnosis import CONNECTIVITY, CREDENTIALS, describe_s3_failure, without_create_hint
from ...core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    catalog_records,
    update_hypervisor_fields,
)
from ...core.progress_limits import progress_timeout_seconds
from ...core.server_defaults import env_int
from ...core.share_accounts import hosts_account, missing_hosts_account
from ...core.storage_tool import (
    StorageToolError,
    describe_bytes,
    disk_tool_immutability_args,
    chain_source_names,
    disk_tool_storage_args,
    disk_tool_supports_retention_till,
    extract_s3_config,
    immutability_is_enabled,
    is_s3_repository,
    list_disk_tool_backups,
    make_durable,
    missing_s3_keys,
    reported_index_digest,
    run_disk_tool_json,
    safe_path_component,
)
from ...core.task_executor import TaskStopRequested, cancel_requested
from ...core.utils import utc_now
from ...services import catalog_events, session_lock, session_manifests
from ...services.backup_mode import (
    continues_chain_message,
    encryption_changed_since_last_backup,
    resolve_job_backup_mode,
)
from ...services.repository_mounts import account_and_domain
from ..hyperv.hyperv_backup import (
    _discard_session,
    _make_task_root,
    _out_of_space_error,
    _previous_manifest,
    _record_left_data,
    _remove_left_session_data,
    _stopped,
    s3_endpoint,
    s3_unreachable,
)
from ..hyperv.vhdx_tool import VhdxToolError, for_hyperv_host
from ..vcenter.vcenter_backup import (
    VCenterBackupError,
    _compression_ratio,
    _dir_size_bytes,
    _emit_progress,
    _point_chain_folder,
    _resolve_backup_storage_layout,
    _resolve_compression_level,
    _resolve_encryption_settings,
    _resolve_immutability_plan,
    _resolve_repository,
    _resolve_tool_timeout_seconds,
    bound_parent_point,
)
from .pve import PveError, PveNode, guest_config_smbios_uuid, in_ha, restore_metadata, smbios_uuid, vm_disks
from .pve_api import PveApiError, Upid, task_error, task_killed, task_succeeded
from .setup import SHARED_STORAGE
from .setup import USER as PVE_USER
from .setup import PveSetupError, ensure_package, package_path, storage_name
from .node_helper import NodeHelperUnsupported, SecretsOffer
from .ssh import NodeShell, SshError

logger = logging.getLogger(__name__)

WORKER_MODE = "pve-abr-nbd-tool"
HYPERVISOR_KIND = "proxmox-ve"
RUN_FOLDER = "/run/abr"
LOCK_WAIT_SECONDS = 5.0
TPM_KEY = "tpmstate0"

ProgressCallback = Callable[[dict[str, object]], None] | None


class PveBackupError(RuntimeError):
    pass


class PveRepositoryUnusable(PveBackupError):
    pass


# ---- progress ------------------------------------------------------------------------------------------------------


def _emit(progress_callback: ProgressCallback, stage: str, progress: int, message: str, **extra: object) -> None:
    _emit_progress(progress_callback, stage, progress, message, worker_mode=WORKER_MODE, **extra)


def _warn(progress_callback: ProgressCallback, stage: str, progress: int, message: str, **extra: object) -> None:
    logger.warning("%s", message)
    _emit(progress_callback, stage, progress, message, log_level="warn", **extra)


def _gib(value: int | float | None) -> str:
    return "unknown" if value is None else describe_bytes(int(value))


# ---- names ---------------------------------------------------------------------------------------------------------


def drive_device(key: str) -> str:
    """The NBD export PVE offers a disk as: its QEMU drive ID, and a separate one for the TPM state."""
    return f"drive-{key}-backup" if key == TPM_KEY else f"drive-{key}"


def backup_name(key: str) -> str:
    """Stable from one backup of a disk to the next, since a synthetic full pairs a disk's backups by name; each
    session has a folder of its own."""
    return key


def run_base(vmid: str, storage: str = SHARED_STORAGE) -> str:
    """The name of a backup's run on its node: its files are <base>.json, .result.json and .stop in /run/abr. A server's
    own storage adds its name, so that the runs of two servers never meet."""
    return f"backup-{vmid}" if storage == SHARED_STORAGE else f"backup-{vmid}-{storage}"


def run_file_path(vmid: str, suffix: str = "json", storage: str = SHARED_STORAGE) -> str:
    return f"{RUN_FOLDER}/{run_base(vmid, storage)}.{suffix}"


_OWN_STORAGE_LOCKS: dict[str, threading.Lock] = {}
_OWN_STORAGE_GUARD = threading.Lock()


def own_storage(cluster: Any, shell: NodeShell, hypervisor_id: str) -> str:
    """Moves an inventory that uses the shared storage to a storage of its own, through the node helper, and has the
    catalog name it from then on; answers what to say about it, or nothing when there was nothing to do. A helper too
    old to add it leaves the inventory on the shared storage."""
    if cluster.access.storage != SHARED_STORAGE:
        return ""
    with _OWN_STORAGE_GUARD:
        lock = _OWN_STORAGE_LOCKS.setdefault(hypervisor_id, threading.Lock())
    with lock:
        record = HYPERVISORS.get(hypervisor_id) or {}
        metadata = dict(record.get("metadata") or {})
        pve = dict(metadata.get("pve") or {})
        name = str(pve.get("storage") or SHARED_STORAGE)
        if name == SHARED_STORAGE:
            name = storage_name(hypervisor_id)
            try:
                shell.helper.ensure_storage(name)
            except NodeHelperUnsupported:
                logger.info("The node helper on %s cannot add a storage; the shared one serves on", shell.address)
                return ""
            pve["storage"] = name
            metadata["pve"] = pve
            update_hypervisor_fields(hypervisor_id, {"metadata": metadata})
        cluster.access.storage = name
    return (
        f"This server now backs up to its own storage {name}, not the shared {SHARED_STORAGE}: PVE keeps a VM's dirty "
        "bitmaps per storage, so the first backup of each VM to it is a full"
    )


# ---- the repository as a node reaches it ---------------------------------------------------------------------------


def node_repository(
    repository: dict[str, Any], abr_path: str, node_address: str
) -> tuple[dict[str, Any], dict[str, str]]:
    """The run file's repository and the secrets it needs: an S3 bucket, or the share of an SMB repository with the
    account the repository gives the hosts, its host account in lock mode and otherwise its one account.

    A local repository is a folder of the appliance alone; the nodes reach it only when the appliance shares it over
    SMB, as it does for Hyper-V hosts.
    """
    name = repository_name(repository)
    if is_s3_repository(repository):
        without_keys = missing_s3_keys(repository)
        if without_keys:
            raise PveBackupError(without_keys)
        s3 = extract_s3_config(repository)
        settings = {
            "access_key": s3["access_key"],
            "path_style": bool(s3.get("path_style")),
            "verify_tls": bool(s3.get("verify_tls", True)),
        }
        if s3.get("endpoint_url"):
            settings["endpoint"] = str(s3["endpoint_url"]).rstrip("/")
        if s3.get("region"):
            settings["region"] = str(s3["region"])
        return {"mode": "s3", "folder": s3["bucket"], "path": abr_path, "s3": settings}, {
            "secret_key": s3["secret_key"]
        }
    try:
        reached = for_hyperv_host(repository, node_address) or repository
    except VhdxToolError as exc:
        raise PveBackupError(str(exc).replace("Hyper-V host", "PVE node")) from exc
    metadata = reached.get("metadata") if isinstance(reached.get("metadata"), dict) else {}
    server = str(reached.get("server") or metadata.get("server") or "").strip().strip("\\/")
    share = str(reached.get("share") or metadata.get("share") or "").strip().replace("\\", "/").strip("/")
    if str(reached.get("type") or "").lower() != "smb" or not server or not share:
        raise PveBackupError(
            f"PVE VMs need an S3 or SMB repository: the nodes write the backups themselves and cannot reach "
            f"{name}, a folder of this backup server. Use an S3 repository, an SMB repository, or share {name} over SMB "
            f'(abr repo share add --name "{name}")'
        )
    root = Path(str(reached.get("path") or "")).expanduser().resolve()
    try:
        relative = PurePosixPath(*Path(abr_path).expanduser().resolve().relative_to(root).parts)
    except ValueError:
        raise PveBackupError(
            f"{abr_path} is outside the folder of repository {name} ({root}), all the nodes reach"
        ) from None
    missing = missing_hosts_account(reached)
    if missing:
        raise PveBackupError(missing)
    account, stored_password = hosts_account(reached)
    username, domain = account_and_domain(account)
    smb = {"share": f"//{server}/{share.split('/')[0]}", "username": username, "version": "3.1.1", "seal": True}
    if domain:
        smb["domain"] = domain
    secrets: dict[str, str] = {}
    password = decrypt_secret(stored_password or "")
    if is_encrypted(password):
        raise PveBackupError(
            f"The stored password of {account}, the account the nodes open the share of repository {name} with, "
            "cannot be decrypted with this backup server's credential key"
        )
    if password:
        secrets["smb_password"] = str(password)
    inside = PurePosixPath(*share.split("/")[1:], *relative.parts[:-1])
    folder = "" if str(inside) == "." else str(inside)
    return {"mode": "file", "folder": folder, "path": relative.name, "smb": smb}, secrets


def repository_name(repository: dict[str, Any]) -> str:
    return str(repository.get("name") or repository.get("id") or "repository")


def repository_problem(
    shell: NodeShell,
    node: str,
    run_repository: dict[str, Any],
    secrets: dict[str, str],
    name: str,
    emit: Callable[..., None],
    repository: dict[str, Any] | None = None,
    session: Path | None = None,
    *,
    writes: bool = True,
) -> str | None:
    """Has the node open the repository as its run will, before anything changes for the run, so that a repository the
    node cannot reach fails the run before vzdump freezes the guest and makes its fleecing images, and before a restore
    stops the VM it replaces or creates a new one. Returns why the node cannot reach it, or None.

    The check gets only the secrets that open the repository, not the encryption key. A node helper too old to check
    lets the run go on unchecked, with a warning; abr-core replaces such a helper before a run, so it is rare.
    """
    needed = {key: value for key, value in secrets.items() if key in ("secret_key", "smb_password")}
    try:
        reason = shell.helper.check_repository(run_repository, needed)
    except NodeHelperUnsupported as exc:
        emit(f"{exc}; the run goes on without checking that node {node} reaches repository {name}", log_level="warn")
        return None
    if reason:
        return unusable_repository_message(node, name, reason, repository, session, writes=writes)
    emit(f"Node {node} reaches repository {name}")
    return None


def s3_refusal(repository: dict[str, Any] | None, reason: str) -> str | None:
    if repository is None or not is_s3_repository(repository) or s3_unreachable(repository, reason):
        return None
    failure = describe_s3_failure(extract_s3_config(repository), reason)
    if failure.check == CONNECTIVITY:
        return None
    if failure.check != CREDENTIALS:
        return failure.message
    return (
        f"{failure.message} If the key was changed on the S3 server, give the repository the current one: "
        f'abr repo edit --name "{repository_name(repository)}" --access-key <key> --secret-key'
    )


def unusable_repository_message(
    node: str,
    name: str,
    reason: str,
    repository: dict[str, Any] | None,
    session: Path | None = None,
    *,
    writes: bool = True,
) -> str:
    refusal = s3_refusal(repository, reason)
    if refusal is not None:
        logger.warning("Node %s could not open repository %s: %s", node, name, reason)
        return f"Node {node} cannot use repository {name}: {refusal}"
    message = f"Node {node} cannot reach repository {name}: {without_create_hint(reason)}"
    cause = repository_access_cause(repository, session, writes=writes)
    return f"{message}. The cause: {cause}" if cause else message


def repository_access_cause(
    repository: dict[str, Any] | None, session: Path | None, *, writes: bool = True
) -> str | None:
    return session_lock.host_access_problem(repository, session, writes=writes) if session is not None else None


def immutability_option(repository: dict[str, Any]) -> dict[str, Any] | None:
    args = disk_tool_immutability_args(repository, takes_retention_till=lambda: True)
    if not args:
        return None
    option = {"mode": args[1]}
    if args[2] == "--retention":
        option["retention_days"] = int(args[3])
    else:
        option["retention_till"] = args[3]
    return option


# ---- full or incremental -------------------------------------------------------------------------------------------


PVE_RUN_FIELDS = {"id": 1, "task_type": 1, "hypervisor_id": 1, "created_at": 1, "result.pve_run": 1}


def _runs_of_vm(hypervisor_id: str, vmid: str) -> Iterator[dict[str, Any]]:
    noted_as = [vmid, int(vmid)] if vmid.isdecimal() else [vmid]
    query = {"result.pve_run.vmid": {"$in": noted_as}, "hypervisor_id": hypervisor_id}
    return task_history.candidates(query, PVE_RUN_FIELDS)


def last_vzdump_task(hypervisor_id: str, vmid: str, exclude_task_id: str) -> str | None:
    """The newest session whose vzdump run of this VM succeeded: PVE moved the VM's bitmaps on with it."""
    newest: tuple[str, str] | None = None
    for record in _runs_of_vm(hypervisor_id, vmid):
        result = record.get("result") if isinstance(record.get("result"), dict) else {}
        run = result.get("pve_run") if isinstance(result.get("pve_run"), dict) else {}
        if (
            str(record.get("id") or "") == exclude_task_id
            or str(record.get("hypervisor_id") or "") != hypervisor_id
            or str(run.get("vmid") or "") != vmid
            or not run.get("vzdump_ok")
        ):
            continue
        finished = str(run.get("finished_at") or "")
        if newest is None or finished > newest[0]:
            newest = (finished, str(record.get("id") or ""))
    return newest[1] if newest else None


def _pve_run(record: Mapping[str, Any]) -> dict[str, Any]:
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    return result.get("pve_run") if isinstance(result.get("pve_run"), dict) else {}


def task_runs(api: Any, upid: str) -> bool:
    """Whether a task that a node's task list gives as RUNNING does run.

    The list gives every task without a recorded end so, and does not look at the task.
    The end is recorded at once only by the pvedaemon worker that started the task.
    When PVE has replaced that worker meanwhile, pvestatd records the end, up to 10 s later.
    The task's own status looks at its process.
    """
    runs = api.task_status(upid).get("status") == "running"
    if not runs:
        logger.info("PVE task %s has ended, though the task list of its node still gives it as running", upid)
    return runs


def _listed_end(entry: Mapping[str, Any]) -> str:
    """How a task of a node's task list stands, when that may have moved a VM's bitmaps on."""
    status = str(entry.get("status") or "")
    if status == "RUNNING" or not entry.get("endtime"):
        return "still runs"
    return "ended OK" if status == "OK" or status.startswith("WARNINGS") else ""


def _asked_end(status: Mapping[str, Any]) -> str:
    """How a task stands by its own status, when that may have moved a VM's bitmaps on."""
    if status.get("status") == "running":
        return "still runs"
    return "ended OK" if task_succeeded(status) else ""


def unseen_runs(
    api: Any, hypervisor_id: str, vmid: str, chained: str, exclude_task_id: str, node: str, token_user: str = ""
) -> list[str]:
    """vzdump runs of the VM since the run its chain rests on that may have moved its bitmaps on unknown to this server.

    These are the runs it recorded without seeing them end, as when following the task failed, that ended OK, still
    run, or are no longer in PVE's history; and successful runs of an AltaStor token that it never recorded, of
    token_user alone when given, as for a server whose storage, and so whose bitmaps, are its own. Each is named by its
    UPID and how it stands. A chain whose own run was not recorded has nothing to compare with.
    A run the task list gives as running is asked for its own status, since the list may not know its end yet.
    """
    chained_run: dict[str, Any] = {}
    runs: dict[str, dict[str, Any]] = {}
    own: set[str] = set()
    for record in _runs_of_vm(hypervisor_id, vmid):
        run = _pve_run(record)
        if str(record.get("hypervisor_id") or "") != hypervisor_id or str(run.get("vmid") or "") != vmid:
            continue
        if str(record.get("id") or "") == chained:
            chained_run = run
        elif str(record.get("id") or "") == exclude_task_id:
            own.add(str(run.get("upid") or ""))
        elif run.get("upid"):
            runs[str(run["upid"])] = run
    try:
        since = Upid.parse(str(chained_run.get("upid") or "")).starttime
    except ValueError:
        return []

    def after_chain(upid: str) -> bool:
        try:
            return upid != chained_run.get("upid") and upid not in own and Upid.parse(upid).starttime >= since
        except ValueError:
            return False

    found: dict[str, str] = {}
    listed: set[str] = set()
    for name in dict.fromkeys(item for item in (node, str(chained_run.get("node") or "")) if item):
        for entry in api.tasks(name, vmid=vmid, typefilter="vzdump", since=since, source="all", limit=500):
            upid = str(entry.get("upid") or "")
            listed.add(upid)
            run = runs.get(upid)
            if not after_chain(upid) or (run is not None and "vzdump_ok" in run):
                continue
            user = Upid.parse(upid).user
            if run is None and (user != token_user if token_user else not user.startswith(f"{PVE_USER}!")):
                continue
            how = _listed_end(entry)
            if how == "still runs":
                how = _asked_end(api.task_status(upid))
            if how:
                found[upid] = how if run is not None else f"{how}, a run this server did not start"
    for upid, run in runs.items():
        if "vzdump_ok" in run or upid in listed or not after_chain(upid):
            continue
        try:
            how = _asked_end(api.task_status(upid))
        except PveApiError as exc:
            how = f"PVE no longer tells how it ended: {exc}"
        if how:
            found[upid] = how
    return [f"{upid} ({how})" for upid, how in found.items()]


def running_vzdump(api: Any, node: str, vmid: str, token_user: str = "") -> str:
    """An AltaStor vzdump task of the VM that runs on the node, of token_user alone when given: one a session lost, or
    on the shared storage another backup server's. Its run files have the names a new run's would get.
    A task the list gives as running counts only when its own status says so too."""
    for entry in api.tasks(node, vmid=vmid, typefilter="vzdump", source="active"):
        try:
            upid = Upid.parse(str(entry.get("upid") or ""))
        except ValueError:
            continue
        if (
            str(entry.get("status") or "") == "RUNNING"
            and (upid.type, upid.id) == ("vzdump", vmid)
            and (upid.user == token_user if token_user else upid.user.startswith(f"{PVE_USER}!"))
            and task_runs(api, upid.text)
        ):
            return upid.text
    return ""


def disk_bitmaps(disks: list[dict[str, Any]], previous: dict[str, Any] | None, incremental: bool) -> dict[str, str]:
    """use for a disk the previous backup of this chain had at the same size, new for any other.

    The sizes compared are those of the guest configuration. A backup records the size PVE exported as well, which
    differs for an EFI disk: its volume holds the OVMF variables, 528 KiB of a 4 MiB volume. Backups made before the
    configured size was recorded compare the exported one.
    """
    if not incremental or previous is None:
        return {disk["drive"]: "new" for disk in disks}
    earlier = {
        str(entry.get("drive") or ""): int(entry.get("configured_bytes") or entry.get("capacity_bytes") or 0)
        for entry in previous.get("disks") or []
        if isinstance(entry, dict)
    }
    return {
        disk["drive"]: (
            "use" if disk["drive"] != TPM_KEY and earlier.get(disk["drive"]) == int(disk["capacity_bytes"]) else "new"
        )
        for disk in disks
    }


def _volume_size(cluster: Any, node: str, disk: dict[str, Any]) -> tuple[int, str]:
    storage = str(disk["storage"] or "")
    if not storage:
        return 0, "it is a device passed through, whose size no storage tells"
    path = f"/nodes/{quote(node, safe='')}/storage/{quote(storage, safe='')}/content/{quote(disk['datastore_path'], safe='')}"
    try:
        info = cluster.api.get(path) or {}
    except PveApiError as exc:
        return 0, f"its storage {storage} does not tell it ({exc})"
    size = info.get("size") if isinstance(info, dict) else None
    if isinstance(size, int) and not isinstance(size, bool) and size > 0:
        return size, ""
    return 0, f"its storage {storage} does not tell it"


def _unsized_advice(vmid: str, node: str, disk: dict[str, Any]) -> str:
    if disk["storage"]:
        return f"Run qm disk rescan --vmid {vmid} on node {node}, then run the job again"
    line = f"{disk['datastore_path']},size=<size>"
    return f"Give it its size with qm set {vmid} --{disk['drive']} {line} on node {node}, then run the job again"


def _size_unsized_disks(cluster: Any, node: str, vmid: str, vm_name: str, disks: list[dict[str, Any]]) -> None:
    unsized = [disk for disk in disks if not disk["capacity_bytes"]]
    if not unsized:
        return
    sizes = cluster.volume_sizes(node, vmid, [disk["datastore_path"] for disk in unsized])
    unknown: list[str] = []
    for disk in unsized:
        size, reason = int(sizes.get(disk["datastore_path"]) or 0), ""
        if not size:
            size, reason = _volume_size(cluster, node, disk)
        disk.update(capacity_bytes=size, capacity_gb=round(size / (1 << 30), 2))
        if not size:
            unknown.append(
                f"The size of disk {disk['drive']} ({disk['datastore_path']}) of VM {vm_name} ({vmid}) is unknown: its line in "
                f"the VM configuration has no size= and {reason}. {_unsized_advice(vmid, node, disk)}"
            )
    if unknown:
        raise PveBackupError(". ".join(unknown))


# ---- the run file --------------------------------------------------------------------------------------------------


def exported_sizes(
    disks: list[dict[str, Any]], previous: dict[str, Any] | None, bitmaps: dict[str, str]
) -> dict[str, int]:
    """The size PVE is expected to report for each disk, which the provider compares before it keeps a bitmap.

    For a disk whose bitmap is kept it is the size PVE exported at the previous backup: an EFI disk exports only the
    OVMF variables of its volume, 528 KiB of 4 MiB. Any other disk is expected at its configured size.
    """
    exported = {
        str(entry.get("drive") or ""): int(entry.get("capacity_bytes") or 0)
        for entry in (previous or {}).get("disks") or []
        if isinstance(entry, dict)
    }
    return {
        disk["drive"]: (exported.get(disk["drive"]) or int(disk["capacity_bytes"]))
        if bitmaps.get(disk["drive"]) == "use"
        else int(disk["capacity_bytes"])
        for disk in disks
    }


def build_run_file(
    *,
    run_id: str,
    task_user: str,
    storage: str,
    vmid: str,
    repository: dict[str, Any],
    secrets: dict[str, str],
    disks: list[dict[str, Any]],
    bitmaps: dict[str, str],
    compression: int,
    immutability: dict[str, Any] | None,
    now: datetime,
    bandwidth_limit: int | None = None,
    sizes: dict[str, int] | None = None,
    fleecing_storage: str = "",
    tool_timeout_seconds: int | None = None,
) -> dict[str, Any]:
    parallel = 1 if bandwidth_limit else env_int("ALTASTOR_PVE_PARALLEL_DISKS")
    options: dict[str, Any] = {"compression": int(compression), "parallel_disks": parallel}
    if immutability:
        options["immutability"] = immutability
    if bandwidth_limit:
        options["bwlimit"] = max(int(bandwidth_limit), 1)
    # The provider frees the fleecing images there that a killed vzdump left without recording them in the VM's config.
    if fleecing_storage:
        options["fleecing_storage"] = fleecing_storage
    base_timeout = tool_timeout_seconds or env_int("BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS")
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    return {
        "format": "abr-pve-run",
        "version": 1,
        "kind": "backup",
        "run_id": run_id,
        "created": now.strftime(stamp),
        "expires": (now + timedelta(minutes=env_int("ALTASTOR_PVE_RUN_FILE_MINUTES"))).strftime(stamp),
        "task_user": task_user,
        "storage": storage,
        "vmid": int(vmid),
        "repository": repository,
        "options": options,
        "disks": {
            drive_device(disk["drive"]): {
                "name": backup_name(disk["drive"]),
                "bitmap": bitmaps[disk["drive"]],
                "size": int((sizes or {}).get(disk["drive"]) or disk["capacity_bytes"]),
                "progress_timeout": progress_timeout_seconds(
                    base_timeout, int(disk["capacity_bytes"]), bandwidth_limit_mib=options.get("bwlimit")
                ),
            }
            for disk in disks
        },
        "secrets": {key: value for key, value in secrets.items() if value},
    }


# ---- one vzdump per node -------------------------------------------------------------------------------------------

_NODE_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_NODE_LOCKS_GUARD = threading.Lock()


def _node_lock(hypervisor_id: str, node: str) -> threading.Lock:
    with _NODE_LOCKS_GUARD:
        return _NODE_LOCKS.setdefault((hypervisor_id, node), threading.Lock())


def _acquire_node(lock: threading.Lock, stopped: Callable[[], bool], waiting: Callable[[], None]) -> bool:
    if lock.acquire(blocking=False):
        return True
    waiting()
    while not stopped():
        if lock.acquire(timeout=LOCK_WAIT_SECONDS):
            return True
    return False


def fleecing_storage(images_storages: list[dict[str, Any]], disks: list[dict[str, Any]], requested: str = "") -> str:
    """An image storage on the node for vzdump's fleecing images, which external providers need: the one asked for,
    else the storage of the VM's first disk, else the first active one."""
    active = [str(item.get("storage")) for item in images_storages if item.get("active", 1) and item.get("enabled", 1)]
    if requested:
        if requested not in active:
            raise PveBackupError(f"Fleecing storage {requested} is not an active storage for VM disks on this node")
        return requested
    for disk in disks:
        if disk.get("storage") in active:
            return str(disk["storage"])
    if not active:
        raise PveBackupError("The node has no active storage for VM disks, which vzdump needs for its fleecing images")
    return active[0]


def fleecing_thick(cluster: PveNode, storage: dict[str, Any]) -> bool:
    """Whether PVE reserves a fleecing image's full size up front: on thick LVM, and on ZFS unless the storage is
    sparse. Directory storage, LVM-thin and Ceph grow an image only as the guest overwrites what the backup has not
    read yet. The storage index tells whether a ZFS storage is sparse: reading one storage's config needs
    Datastore.Allocate, which abr-core's role does not have."""
    kind = str(storage.get("type") or "")
    if kind == "lvm":
        return True
    if kind != "zfspool":
        return False
    try:
        configs = cluster.api.get("/storage", type=kind) or []
    except PveApiError:
        return True
    name = str(storage.get("storage") or "")
    config = next((item for item in configs if isinstance(item, dict) and str(item.get("storage")) == name), {})
    return str(config.get("sparse") or "0") != "1"


def fleecing_room(storage: dict[str, Any], needed: int, thick: bool, floor: int) -> tuple[str | None, str | None]:
    """Whether the fleecing storage has room for a backup whose disks hold needed bytes: why the backup cannot start,
    and a warning. A storage that does not report its free space is not checked."""
    name = str(storage.get("storage") or "")
    if storage.get("avail") is None or needed <= 0:
        return None, None
    avail = int(storage.get("avail") or 0)
    if avail >= needed:
        return None, None
    if thick:
        return (
            f"Fleecing storage {name} has {_gib(avail)} free, and PVE reserves the full size of the VM's disks there, "
            f"{_gib(needed)}: free room on it, or give the job another fleecing storage",
            None,
        )
    if avail < min(floor, needed):
        return (
            f"Fleecing storage {name} has only {_gib(avail)} free, too little for the copies vzdump keeps there of "
            "what the guest overwrites during the backup: free room on it, or give the job another fleecing storage",
            None,
        )
    return None, (
        f"Fleecing storage {name} has {_gib(avail)} free, less than the VM's disks, {_gib(needed)}: if the guest "
        f"overwrites more than that before the backup has read it, the backup fails"
    )


# ---- following the task --------------------------------------------------------------------------------------------

_PERCENT = re.compile(r"^INFO: (drive-[a-z]+[0-9]+(?:-backup)?): ([0-9]{1,3})%$")
_STARTED = re.compile(r"^INFO: (drive-\S+): (full|incremental) backup to \S+, bitmap (\w+)$")
_FINISHED = re.compile(r"^INFO: (drive-\S+): (full|incremental) backup \S+, ([0-9]+) bytes read, ([0-9]+) stored$")
_BITMAP = re.compile(r"^INFO: (\S+): dirty-bitmap status: (.+)$")

# A backup file's headers and index, which make data that does not compress take more than was read of it: a few KiB a
# file and well under one percent of the data.
STORED_OVERHEAD_BYTES = 64 << 10


class TaskLog:
    """Turns the provider's lines in the task log into progress and messages: the start and end of each disk, the
    bitmap PVE kept or made, and errors. Each disk's percent counts by its size.

    Every progress report also says what the run has read and stored so far, as a VMware or Hyper-V session does
    (ABR-694): a disk that is done counts with the bytes the provider reported for it; a disk in a full backup counts
    its percent of the data it holds when its storage tells that (held), as a vSphere disk follows the data CBT says it
    holds. The percent is of the data the disk's export reports, not of its size, so where the storage does not tell it,
    as LVM-thin does not, its size says nothing about the bytes read (ABR-806): such a disk counts with what the run has
    stored since the last disk was done, less what the backup files add to the data, which it has read at least, and in
    full once it is done. A disk in an incremental, whose percent is of its dirty blocks alone, counts once it is done.
    The bytes read never go back while the run goes on. What is stored is measured in the session's folder when this
    server sees it (a local or SMB repository), and is otherwise the sum of the disks that are done. tick() reports the
    same between the provider's lines, which come only every ten percent of a disk."""

    def __init__(
        self,
        sizes: dict[str, int],
        emit: Callable[..., None],
        start: int = 15,
        span: int = 73,
        *,
        held: dict[str, int] | None = None,
        measure_stored: Callable[[], int] | None = None,
        tick_seconds: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # What a full backup of a disk will read, for the disks whose storage tells it before it does.
        self.expected = {
            device: min(int(data), int(sizes.get(device) or data)) for device, data in (held or {}).items() if data > 0
        }
        self.read_floor = 0
        self.sizes = {device: max(size, 1) for device, size in sizes.items()}
        self.percent: dict[str, int] = {}
        self.kind: dict[str, str] = {}
        self.read_done: dict[str, int] = {}
        self.stored_done: dict[str, int] = {}
        self.emit = emit
        self.start = start
        self.span = span
        self.lines = 0
        self.message = ""
        self.measure_stored = measure_stored
        self.tick_seconds = tick_seconds
        self.clock = clock
        self.reported_at: float | None = None
        self.reported: tuple[int, int] | None = None

    def progress(self) -> int:
        total = sum(self.sizes.values()) or 1
        done = sum(self.sizes[device] * self.percent.get(device, 0) / 100 for device in self.sizes)
        return self.start + int(self.span * done / total)

    def counters(self) -> dict[str, int]:
        done = stored = sum(self.stored_done.values())
        if self.measure_stored is not None:
            try:
                # The folder never holds less than the disks that are done, whatever the share's cache says.
                stored = max(stored, int(self.measure_stored()))
            except OSError:
                pass
        running = [device for device, kind in self.kind.items() if kind == "full" and device not in self.read_done]
        reading = sum(self.expected.get(device, 0) * self.percent.get(device, 0) // 100 for device in running)
        if any(device not in self.expected for device in running):
            overhead = (stored - done) // 100 + STORED_OVERHEAD_BYTES * len(self.kind)
            reading = max(reading, stored - done - overhead)
        self.read_floor = max(self.read_floor, sum(self.read_done.values()) + reading)
        return {"processed_bytes": self.read_floor, "transferred_bytes": stored}

    def _report(self, message: str, **extra: object) -> None:
        self.message = message
        counters = self.counters()
        self.reported_at = self.clock()
        self.reported = (counters["processed_bytes"], counters["transferred_bytes"])
        self.emit("transfer", self.progress(), message, **extra, **counters)

    def tick(self) -> None:
        """Reports the counters again when they moved and the last report is tick_seconds old, so that a console
        shows a live rate between the provider's lines. Never writes a session log line."""
        if self.reported_at is None or self.clock() - self.reported_at < self.tick_seconds:
            return
        counters = self.counters()
        if (counters["processed_bytes"], counters["transferred_bytes"]) == self.reported:
            self.reported_at = self.clock()
            return
        self._report(self.message, log_entry=False)

    def line(self, text: str) -> None:
        self.lines += 1
        text = text.rstrip()
        percent = _PERCENT.match(text)
        if percent:
            self.percent[percent.group(1)] = min(int(percent.group(2)), 100)
            self._report(f"{percent.group(1)}: {percent.group(2)}%", log_entry=False)
            return
        started = _STARTED.match(text)
        finished = _FINISHED.match(text)
        if finished:
            device = finished.group(1)
            self.percent[device] = 100
            self.kind[device] = finished.group(2)
            self.read_done[device] = int(finished.group(3))
            self.stored_done[device] = int(finished.group(4))
            self._report(
                f"{device}: {finished.group(2)} backup done, {_gib(int(finished.group(3)))} read, "
                f"{_gib(int(finished.group(4)))} stored",
            )
        elif started:
            self.kind[started.group(1)] = started.group(2)
            self._report(f"{started.group(1)}: {started.group(2)} backup, PVE bitmap {started.group(3)}")
        elif _BITMAP.match(text):
            match = _BITMAP.match(text)
            assert match is not None
            self._report(f"{match.group(1)}: dirty bitmap {match.group(2)}")
        elif text.startswith("ERROR:") or text.startswith("TASK ERROR:"):
            self.emit("transfer", self.progress(), text, log_level="error")


def _volume_data_bytes(cluster: PveNode, node: str, vmid: str, disks: list[dict[str, Any]]) -> dict[str, int]:
    """The data each disk's volume holds, where its storage tells it; only the live counter of a full uses it."""
    try:
        return cluster.volume_data_bytes(node, vmid, [str(disk["datastore_path"]) for disk in disks])
    except Exception as exc:  # noqa: BLE001 - a coarser live counter is no reason to fail a backup
        logger.info("Could not read how much data the disks of VM %s hold (%s); the live read counter follows what is stored", vmid, exc)
        return {}


_FREEZE_ISSUED = "issuing guest-agent 'fs-freeze' command"
_THAW_ISSUED = "issuing guest-agent 'fs-thaw' command"
_FREEZE_SKIPPED = re.compile(r"skipping guest(?: filesystem freeze -|-agent 'fs-freeze',)\s*(.+)$")
_FREEZE_OFF_KEYS = ("freeze-fs", "freeze-fs-on-backup", "guest-fsfreeze")
_PVE_TRUE = ("1", "on", "yes", "true")


def quiesce_line(state: dict[str, Any], text: str) -> bool:
    follows_freeze = state.pop("after_freeze", False)
    if _FREEZE_ISSUED in text:
        state.update(freeze="issued", after_freeze=True)
        return False
    if _THAW_ISSUED in text:
        state["thaw"] = True
        return False
    skipped = _FREEZE_SKIPPED.search(text)
    if skipped:
        state.update(freeze="skipped", skip_reason=skipped.group(1).strip())
        return False
    if follows_freeze and text.startswith("ERROR:"):
        detail = text.split(":", 1)[1].strip()
        state["error"] = f"{state['error']} {detail}" if state.get("error") else detail
        state["after_freeze"] = True
        return True
    return False


def _agent_options(agent: Any) -> tuple[bool, bool]:
    enabled, freeze = False, True
    for index, part in enumerate(str(agent or "").split(",")):
        key, _, value = part.strip().partition("=")
        key, value = key.strip().lower(), value.strip().lower()
        if index == 0 and not value:
            enabled = key in _PVE_TRUE
        elif key == "enabled":
            enabled = value in _PVE_TRUE
        elif key in _FREEZE_OFF_KEYS:
            freeze = value in _PVE_TRUE
    return enabled, freeze


def backup_consistency(
    quiesce: dict[str, Any] | None, *, running: bool, agent: Any, vm_name: str, vmid: str
) -> tuple[str | None, str | None, str | None]:
    if quiesce is None:
        return None, None, None
    tail = "the backup is crash consistent"
    freeze = quiesce.get("freeze")
    reason = str(quiesce.get("skip_reason") or "")
    enabled, _freeze_on = _agent_options(agent)
    if freeze == "issued" and not quiesce.get("error"):
        return "filesystem", None, None
    if freeze == "issued":
        return (
            "crash",
            "freeze_failed",
            f"The QEMU guest agent of VM {vm_name} could not freeze its file systems ({quiesce['error']}), so {tail}",
        )
    if freeze == "skipped" and "already frozen" in reason:
        return "filesystem", None, None
    if freeze == "skipped" and "not running" in reason:
        return (
            "crash",
            "agent_not_running",
            (
                f"The QEMU guest agent is enabled for VM {vm_name} but does not answer in the guest, so its file "
                f"systems were not frozen and {tail}. Start the qemu-guest-agent service in the guest"
            ),
        )
    if freeze == "skipped" and "disabled" in reason and enabled:
        return (
            "crash",
            "freeze_disabled",
            f"Freezing the file systems on backup is turned off for VM {vm_name} (guest agent option freeze-fs), so {tail}",
        )
    if freeze is None and not running:
        return "crash", "vm_not_running", None
    if (freeze == "skipped" and "disabled" in reason) or (freeze is None and not enabled):
        return (
            "crash",
            "agent_disabled",
            (
                f"The QEMU guest agent is not enabled for VM {vm_name}, so its file systems were not frozen and "
                f"{tail}. Install the agent in the guest and enable it: qm set {vmid} --agent 1"
            ),
        )
    return "crash", "not_frozen", f"vzdump did not freeze the file systems of VM {vm_name}, so {tail}"


# ---- the result ----------------------------------------------------------------------------------------------------


def disk_outputs(
    result: dict[str, Any], disks: list[dict[str, Any]], repository: dict[str, Any], abr_path: str
) -> list[dict[str, Any]]:
    """The manifest's disk entries, from the result file and the disks found in the VM's configuration."""
    outputs = []
    storage_mode = "s3" if is_s3_repository(repository) else "local"
    for index, disk in enumerate(disks, start=1):
        device = drive_device(disk["drive"])
        entry = (result.get("disks") or {}).get(device) or {}
        tool = entry.get("tool") if isinstance(entry.get("tool"), dict) else {}
        if entry.get("status") != "ok":
            raise PveBackupError(
                f"Disk {disk['drive']} has no backup in the provider's result: "
                f"{entry.get('error') or entry.get('status') or 'PVE did not offer it'}"
            )
        incremental = entry.get("kind") == "incremental"
        logical = int(tool.get("raw_data_size") or 0)
        stored = int(tool.get("stored_data_size") or 0)
        size = int(entry.get("size") or disk["capacity_bytes"])
        bitmap = str(entry.get("bitmap_name") or tool.get("change_id") or "")
        outputs.append(
            {
                "index": index,
                "disk_label": disk["drive"],
                "drive": disk["drive"],
                "device": device,
                "datastore_path": disk["datastore_path"],
                "storage": disk["storage"],
                "format": disk["format"],
                "uuid": None,
                "capacity_bytes": size,
                "configured_bytes": int(disk["capacity_bytes"]),
                "capacity_gb": round(size / (1 << 30), 2),
                "logical_sector_size": int(tool.get("sector_size") or 512),
                "physical_sector_size": int(tool.get("physical_sector_size") or 512),
                "bitmap_requested": entry.get("bitmap_requested"),
                "bitmap_granted": entry.get("bitmap_granted"),
                "change_id": bitmap,
                "previous_change_id": bitmap if incremental else "",
                "store_mode": "incremental" if incremental else "full",
                "logical_bytes": logical,
                "stored_bytes": stored,
                "compression_ratio": _compression_ratio(logical, stored),
                "destination_path": "",
                "parent_path": "",
                "storage_mode": storage_mode,
                "repository_type": storage_mode,
                "repository_id": str(repository.get("id") or ""),
                "abr_path": abr_path,
                "abr_backup_name": str(entry.get("name") or backup_name(disk["drive"])),
                **reported_index_digest(tool),
            }
        )
    return outputs


def session_kind(outputs: list[dict[str, Any]], incremental_wanted: bool, reason: str) -> tuple[str, str, bool]:
    """The session's type, its reason, and whether it is incremental: a full when every disk was backed up in full,
    which an incremental becomes when PVE lost every bitmap."""
    if all(output["store_mode"] == "full" for output in outputs):
        return "ActiveFull", ("IncrementalFallbackToFull" if incremental_wanted else reason), False
    return "Incremental", reason, True


# ---- the session ---------------------------------------------------------------------------------------------------


def _hypervisor(task: dict[str, Any]) -> dict[str, Any]:
    hypervisor = HYPERVISORS.get(str(task.get("hypervisor_id") or ""))
    if not hypervisor:
        raise PveBackupError(f"Hypervisor not found: {task.get('hypervisor_id')}")
    if hypervisor.get("kind") != HYPERVISOR_KIND:
        raise PveBackupError(f"A Proxmox VE backup needs a Proxmox VE inventory, got {hypervisor.get('kind')!r}")
    return hypervisor


def _target(task: dict[str, Any]) -> dict[str, Any]:
    resource_type = str(task.get("resource_type") or "")
    external_id = str(task.get("resource_external_id") or "")
    if resource_type != "virtual_machine":
        raise PveBackupError(
            "Proxmox VE backs up whole VMs: vzdump takes every disk of the VM that is not marked backup=0"
        )
    resource = RESOURCES_BY_HV.get(str(task.get("hypervisor_id") or ""), {}).get((resource_type, external_id))
    if not resource:
        raise PveBackupError(
            f"VM {external_id} is no longer in the inventory of this Proxmox VE cluster. Run inventory rescan if it is "
            "still there; if it has been deleted, it cannot be backed up"
        )
    return resource


_POINTS_GONE = {"deleting", "deleted"}


def recorded_smbios_uuid(point: dict[str, Any]) -> str:
    manifest = session_manifests.point_manifest(point)
    vm_config = manifest.get("vm_config") if isinstance(manifest.get("vm_config"), dict) else {}
    return guest_config_smbios_uuid(vm_config.get("guest_config"))


def replaced_vm(job_id: str, vmid: str, current_uuid: str) -> tuple[dict[str, Any], str] | None:
    if not job_id or not current_uuid:
        return None
    points = sorted(
        (
            point
            for point in catalog_records(BACKUPS)
            if str(point.get("job_id") or "") == job_id
            and str(point.get("vm_id") or "") == vmid
            and str(point.get("status") or "") not in _POINTS_GONE
        ),
        key=lambda point: str(point.get("created_at") or ""),
        reverse=True,
    )
    for point in points:
        recorded = recorded_smbios_uuid(point)
        if recorded:
            return None if recorded == current_uuid else (point, recorded)
    return None


def replaced_vm_message(vmid: str, vm_name: str, node: str, current_uuid: str, point: dict[str, Any], recorded: str) -> str:
    return (
        f"VM {vm_name} ({vmid}) on node {node} is not the VM this job backed up: its SMBIOS UUID is {current_uuid}, and "
        f"restore point {point.get('id')} of VMID {vmid} was taken from a VM with {recorded}. The VM was deleted and "
        "another created under its VMID, so this job does not back the new one up onto the deleted VM's chain. Back the "
        "new VM up with a job of its own, and remove it from this job; the deleted VM's restore points stay restorable"
    )


def _record_run(progress_callback: ProgressCallback, run: dict[str, Any]) -> None:
    if progress_callback is None:
        return
    try:
        progress_callback({"updated_at": utc_now(), "log_entry": False, "pve_run": dict(run)})
    except TaskStopRequested:
        pass


# A session records this state before it starts its PVE task, and the task's UPID once PVE has answered.
STARTING = "starting"
# How far apart the clocks of the appliance and a node may be when a session looks for the task it started.
START_SLACK_SECONDS = 600


def find_started_task(
    api: Any, node: str, *, vmid: str, task_type: str, user: str, run_id: str, since: float, any_of_vm: bool = False
) -> str | None:
    """The task a session started but did not record, because abr-core stopped in between: a task of the VM started by
    abr-core's token since the session prepared it, whose log names the run, as the provider's first line does. With
    any_of_vm, the newest such task counts too when none names the run, for a VMID the session chose for itself."""
    candidates = sorted(
        (
            item
            for item in api.tasks(
                node,
                vmid=vmid,
                typefilter=task_type,
                since=max(int(since) - START_SLACK_SECONDS, 0),
                source="all",
                limit=100,
            )
            if str(item.get("user") or "") == user and item.get("upid")
        ),
        key=lambda item: int(item.get("starttime") or 0),
    )
    for item in candidates:
        if any(f"run {run_id}:" in line for line in api.task_log(str(item["upid"]), 0, limit=50)):
            return str(item["upid"])
    return str(candidates[-1]["upid"]) if any_of_vm and candidates else None


# How long the provider may take to end a stopped backup before its task is stopped through PVE. It ends the backup at
# its next step: within seconds while it reads the disks, once the guest's freeze is done when the stop comes during
# one, and vzdump's clean-up takes up to a minute or two more.
PROVIDER_STOP_SECONDS = 300.0
# PVE lets a guest freeze take an hour, and vzdump goes on to the provider after it: a task still running this long
# after the stop is stopped through PVE even during a freeze.
FREEZE_STOP_SECONDS = 3900.0

_GLOBAL_LOCK_WAIT = "trying to get global lock - waiting"
_GLOBAL_LOCK_GOT = "got global lock"
_LOCK_LINES = 20
# What vzdump says when it waited for its lock per node until lockwait ran out.
_LOCK_TIMEOUT = "can't acquire lock '/var/run/vzdump.lock'"
# vzdump gives up waiting for its lock this long before the run file expires.
LOCK_WAIT_MARGIN_MINUTES = 5
_STARTED_ON_VM = "Starting Backup of VM"


class TaskStop:
    """Stops a backup's vzdump task so that vzdump cleans up after itself; wait_task calls it on each look at the task
    until it is done.

    PVE stops a task with SIGTERM to its process group and SIGKILL 5 s later. vzdump takes the SIGTERM for a failed step
    in several places, the guest agent's freeze among them, and goes on until the SIGKILL ends it before its clean-up:
    the VM keeps the lock backup, QEMU keeps the snapshot access and the fleecing images, and a guest whose freeze was
    under way stays frozen. So the provider is asked instead, through the node helper's stop file, and fails the backup
    at its next step; vzdump's own error path then runs. The task is stopped through PVE only when it has not started
    on the VM yet, as when it waits for vzdump's global lock, when the provider cannot be asked, or when the provider
    has not ended it in time, and never while the guest agent freezes the guest. What a kill leaves is repaired once
    the task has ended (see clean_backup).
    """

    def __init__(
        self,
        api: Any,
        shell: NodeShell,
        upid: str,
        vmid: str,
        run_id: str,
        emit: Callable[..., None],
        progress: Callable[[], int] = lambda: 50,
        clock: Callable[[], float] = time.monotonic,
        storage: str = SHARED_STORAGE,
    ) -> None:
        self.api = api
        self.storage = storage
        self.shell = shell
        self.upid = upid
        self.vmid = vmid
        self.run_id = run_id
        self.emit = emit
        self.progress = progress
        self.clock = clock
        self.started = False
        self.waiting_for_lock = False
        self.freezing = False
        self.thawing = False
        self.asked_at: float | None = None
        self.provider_asked = False
        self.killed = False

    def line(self, text: str) -> None:
        """Follows the task log: whether vzdump has started on the VM, and whether the guest agent freezes it. The
        thaw counts as part of the freeze until the line after it."""
        if self.thawing:
            self.freezing = self.thawing = False
        if _GLOBAL_LOCK_WAIT in text:
            self.waiting_for_lock = True
        elif _STARTED_ON_VM in text:
            self.started = True
            self.waiting_for_lock = False
        elif _FREEZE_ISSUED in text:
            self.freezing = True
        elif _THAW_ISSUED in text:
            self.thawing = True

    def __call__(self) -> bool:
        now = self.clock()
        if self.asked_at is None:
            self.asked_at = now
            self.provider_asked = self._ask_provider()
        if self.waiting_for_lock and not self.started:
            return self._kill("vzdump waits for its global lock and has not started on the VM yet")
        if not self.provider_asked:
            return False if self.freezing else self._kill("the provider could not be asked to stop")
        waited = now - self.asked_at
        if waited >= FREEZE_STOP_SECONDS or (waited >= PROVIDER_STOP_SECONDS and not self.freezing):
            return self._kill(f"the provider had not ended the backup {int(waited)} s after it was asked to")
        return False

    def ask_provider(self) -> bool:
        """Asks the provider to end the backup at its next step, once; answers whether it could be asked."""
        if not self.provider_asked:
            self.provider_asked = self._ask_provider()
        return self.provider_asked

    def _ask_provider(self) -> bool:
        try:
            self.shell.helper.stop_run(run_base(self.vmid, self.storage), self.run_id)
        except (SshError, OSError) as exc:
            logger.warning("Could not ask the provider on %s to stop run %s: %s", self.shell.address, self.run_id, exc)
            return False
        self.emit(
            "transfer",
            self.progress(),
            "Asked the provider to stop the backup at its next step, so that vzdump cleans up",
        )
        return True

    def _kill(self, why: str) -> bool:
        self.emit("transfer", self.progress(), f"Stopping vzdump task {self.upid} through PVE: {why}")
        self.api.stop_task_once(self.upid)
        self.killed = True
        return True


def _lost_run(run_state: dict[str, Any], task_stop: TaskStop, progress_callback: ProgressCallback) -> str:
    """Following the vzdump task failed while it may still run. The provider is asked to end it at its next step, and
    the run is recorded with its end unknown: the next backup of the VM asks PVE how it ended before it uses the
    bitmaps, which a run that ended well moved on. Answers what to say about it."""
    run_state.update({"outcome": "unknown", "lost_at": utc_now()})
    _record_run(progress_callback, run_state)
    asked = task_stop.ask_provider()
    return (
        f"vzdump task {run_state['upid']} may still run on node {run_state['node']}: "
        + ("the provider was asked to end it" if asked else "the provider could not be asked to end it")
        + "; the next backup of the VM checks how it ended before it uses the dirty bitmaps"
    )


def clean_backup(
    shell: NodeShell, node: str, vmid: str, freeze: bool, emit: Callable[..., None], storage: str = SHARED_STORAGE
) -> str:
    """Has the node helper repair what a vzdump task that ended without its clean-up left on its VM: the lock backup,
    the snapshot access and fleecing images, a VM started for the backup, and with freeze the guest's frozen file
    systems. Returns what is still left, with the commands that clear it, or an empty text."""
    try:
        answer = shell.helper.clean_backup(run_base(vmid, storage), freeze=freeze)
    except (SshError, OSError) as exc:
        logger.warning("Could not repair what the vzdump task left on VM %s on %s: %s", vmid, shell.address, exc)
        return (
            f"The vzdump task ended without its clean-up, and the node helper on {node} could not repair VM {vmid}: "
            f"{exc}. On the node, thaw the guest with qm guest cmd {vmid} fsfreeze-thaw, free the VM's fleecing images "
            f"vm-{vmid}-fleece-N with pvesm free, and remove the lock with qm unlock {vmid}"
        )
    done = [str(item) for item in answer.get("done") or []]
    left = [str(item) for item in answer.get("left") or []]
    if done:
        emit("finalize", 89, f"The vzdump task ended without its clean-up; on node {node} AltaStor " + "; ".join(done))
    return f"On node {node}, what the vzdump task left on VM {vmid} stays: " + "; ".join(left) if left else ""


def _remove_run_files(shell: NodeShell, vmid: str, storage: str = SHARED_STORAGE) -> None:
    try:
        shell.helper.remove_run(run_base(vmid, storage))
    except (SshError, OSError) as exc:
        logger.warning("Could not remove the run files of %s on %s: %s", run_base(vmid, storage), shell.address, exc)


def _read_result(shell: NodeShell, vmid: str, run_id: str, storage: str = SHARED_STORAGE) -> dict[str, Any] | None:
    data = shell.helper.get_result(f"{run_base(vmid, storage)}.result.json")
    if not data:
        return None
    try:
        result = json.loads(data)
    except ValueError:
        logger.warning("The result file of VM %s on %s is not JSON", vmid, shell.address)
        return None
    return result if isinstance(result, dict) and str(result.get("run_id") or "") == run_id else None


_SHARE_MOUNT = "/run/abr/mnt/"
_SHARE_LOST = re.compile(
    r"Resource temporarily unavailable|Host is down|Connection reset by peer|Input/output error|Connection timed out"
    r"|No route to host|Network is unreachable|Stale file handle",
    re.IGNORECASE,
)
_LOST_DRIVE = re.compile(r"/run/abr/mnt/[^']*/([A-Za-z]+\d+)\.abr[a-z]'")


def lost_share_message(node: str, share: str, message: str) -> str | None:
    if not share or _SHARE_MOUNT not in message or not _SHARE_LOST.search(message):
        return None
    drives = sorted(set(_LOST_DRIVE.findall(message)))
    verb = "writing" if re.search(r"\bwriting\b|\bwrite\b", message, re.IGNORECASE) else "reading"
    doing = f" while {verb} {', '.join(drives)}" if drives else ""
    return f"{node} lost the repository share {share}{doing}: {message}"


_LEFT_BY_HAND = re.compile(
    r";?\s*(?:Failed to remove the partial backup '[^']*', it has to be deleted manually!"
    r"|the partial backup '[^']*' could not be removed, delete it with the 'remove' command)",
    re.IGNORECASE,
)
_FAILED_DRIVES = re.compile(r"backup of ((?:drive-[a-z]+\d+ ?)+) failed")
_S3_EVIDENCE = re.compile(r"curlCode|multipart upload|\bS3\b", re.IGNORECASE)
_S3_NOT_ACCESSIBLE = "is not accessible at endpoint"
_TASK_LOG_SAYS = "; the task log says: "


def without_removal_advice(message: str) -> str:
    return re.sub(r"(?:;\s*){2,}", "; ", _LEFT_BY_HAND.sub("", message)).strip(" ;")


def lost_s3_message(node: str, repository: dict[str, Any], message: str) -> str | None:
    reason = message.split(_TASK_LOG_SAYS)[0]
    if not s3_unreachable(repository, reason) or not _S3_EVIDENCE.search(reason) or _S3_NOT_ACCESSIBLE in reason:
        return None
    found = _FAILED_DRIVES.search(reason)
    drives = [drive.removeprefix("drive-") for drive in found.group(1).split()] if found else []
    bucket = str(extract_s3_config(repository).get("bucket") or "")
    where = s3_endpoint(repository, message).rstrip("/")
    if bucket and not where.startswith("of "):
        where += f" (bucket {bucket})"
    doing = f" while writing {', '.join(drives)}" if drives else ""
    return f"{node} lost the connection to the S3 storage {where}{doing}: {message}"


def _removal_command(repository: dict[str, Any], abr_path: str) -> str:
    config = extract_s3_config(repository)
    endpoint = str(config.get("endpoint_url") or "").rstrip("/")
    target = f"s3://{config.get('bucket') or ''}/{abr_path.strip('/')}/"
    return "aws s3 rm --recursive " + (f"--endpoint-url {endpoint} " if endpoint else "") + target


def left_in_storage(repository: dict[str, Any], abr_path: str, stranded: list[str] | None) -> str:
    if stranded is None:
        return (
            f"AltaStor could not reach the S3 storage to remove what this run wrote in {abr_path}: once it answers, "
            f"delete what stays there with an S3 client, for example {_removal_command(repository, abr_path)}"
        )
    names = ", ".join(stranded)
    if immutability_is_enabled(extract_s3_config(repository).get("immutability")):
        return (
            f"Object Lock keeps {names} that this run wrote in {abr_path}: "
            + ("they belong" if len(stranded) > 1 else "it belongs")
            + " to no restore point and can only be removed once its retention expires"
        )
    return (
        f"AltaStor could not remove {names} that this run wrote in {abr_path}: delete "
        f"{'them' if len(stranded) > 1 else 'it'} with an S3 client, for example "
        f"{_removal_command(repository, abr_path)}"
    )


def _left_in_bucket(repository: dict[str, Any], abr_path: str, written: list[str], stranded: list[str]) -> str:
    if not is_s3_repository(repository) or not written:
        return ""
    if not stranded:
        try:
            stranded = sorted(list_disk_tool_backups(repository, abr_path) & set(written))
        except StorageToolError as exc:
            logger.warning("Could not check what the failed session left in %s: %s", abr_path, exc)
            return left_in_storage(repository, abr_path, None)
    return left_in_storage(repository, abr_path, stranded) if stranded else ""


def _told(line: str) -> str:
    cleaned = without_removal_advice(line)
    return "" if cleaned != line and cleaned.endswith(":") else cleaned


def _repeats(line: str, reason: str) -> bool:
    """Whether a disk's error line of the task log only repeats a reason that names that disk alone. With several
    disks named, the line still tells which of them the cause is of."""
    device, _, said = line.partition(": ")
    named = _FAILED_DRIVES.search(reason)
    return bool(said) and named is not None and named.group(1).split() == [device] and said in reason


def lock_wait_minutes() -> int:
    """How long vzdump waits for another backup that holds the node's lock: the run file's life less a margin, so that
    a long wait ends with vzdump's own timeout, which says why, before the provider refuses the expired run file."""
    life = env_int("ALTASTOR_PVE_RUN_FILE_MINUTES")
    return max(1, life - min(LOCK_WAIT_MARGIN_MINUTES, life // 2))


def lock_holders(api: Any, node: str, upid: str) -> list[str]:
    """The other vzdump tasks that run on the node, one of which holds its lock, each by its UPID and user."""
    holders = []
    for entry in api.tasks(node, typefilter="vzdump", source="active"):
        other = str(entry.get("upid") or "")
        if not other or other == upid or str(entry.get("status") or "") != "RUNNING":
            continue
        try:
            user = Upid.parse(other).user
        except ValueError:
            holders.append(other)
            continue
        if task_runs(api, other):
            holders.append(f"{other} of {user}")
    return holders


def lock_holders_or_none(api: Any, node: str, upid: str) -> list[str]:
    try:
        return lock_holders(api, node, upid)
    except PveApiError as exc:
        logger.warning("Could not list the vzdump tasks of node %s: %s", node, exc)
        return []


def lock_wait_message(vmid: str, node: str, holders: list[str]) -> str:
    held = f"vzdump task {', '.join(holders)}" if holders else "another backup"
    return (
        f"vzdump of VM {vmid} waits for the backup lock of node {node}, which {held} holds: Proxmox VE allows one VM "
        f"backup at a time on a node. It goes on once that backup has ended, and gives up after {lock_wait_minutes()} "
        "minutes"
    )


def _task_started_at(upid: str) -> float:
    try:
        return float(Upid.parse(upid).starttime)
    except ValueError:
        return time.time()


def lock_got_message(vmid: str, node: str, waited_seconds: float) -> str:
    waited = f"{int(waited_seconds)} s" if waited_seconds < 120 else f"{int(waited_seconds // 60)} min"
    return f"vzdump of VM {vmid} got the backup lock of node {node} after {waited} and goes on"


def lock_timeout_message(vmid: str, node: str, holders: list[str]) -> str:
    held = f"vzdump task {', '.join(holders)}" if holders else "another backup"
    return (
        f"vzdump of VM {vmid} on node {node} waited {lock_wait_minutes()} minutes for the node's backup lock, which "
        f"{held} held, and gave up: Proxmox VE allows one VM backup at a time on a node. Back the VM up again once "
        "that backup has ended; the job's retries do so"
    )


def _failure(vmid: str, node: str, status: dict[str, Any], result: dict[str, Any] | None, errors: list[str]) -> str:
    error = _told(str((result or {}).get("error") or "").strip())
    reason = error or task_error(status) or "unknown error"
    if task_killed(status) and not error:
        reason = 'the task was killed before vzdump\'s clean-up ran (PVE reports "unexpected status")'
    elif result is not None and result.get("status") == "running":
        reason = f"the provider ended without a result ({task_error(status) or 'the task ended'})"
    elif result is None and task_succeeded(status):
        reason = "the provider left no result file for this run"
    # An error line of the task log that tells more than the reason, such as vzdump's own: not its summary lines.
    told = [_told(line) for line in errors]
    more = [
        line
        for line in told
        if line and line not in reason and reason not in line and line != "job errors" and not _repeats(line, reason)
    ]
    return f"vzdump of VM {vmid} on node {node} failed: {reason}" + (f"{_TASK_LOG_SAYS}{more[0]}" if more else "")


def disks_stopped_by_another(result: dict[str, Any] | None) -> list[str]:
    """What to warn of for each disk that did not fail itself but was not backed up because another one had failed."""
    disks = (result or {}).get("disks") or {}
    return [
        f"{device} was not backed up: {entry.get('error') or 'another disk failed'}"
        for device, entry in sorted(disks.items())
        if isinstance(entry, dict) and entry.get("stopped_by")
    ]


def _find_unrecorded(
    cluster: PveNode, earlier_run: dict[str, Any], vmid: str, task_id: str, emit: Callable[..., None]
) -> dict[str, Any] | None:
    """The vzdump run a session started before the server stopped, to follow again, or None when it never started."""
    node = str(earlier_run.get("node") or "")
    upid = find_started_task(
        cluster.api,
        node,
        vmid=vmid,
        task_type="vzdump",
        user=cluster.access.token_id,
        run_id=str(earlier_run.get("run_id") or task_id),
        since=float(earlier_run.get("prepared_at") or 0),
    )
    if upid is None:
        emit(
            "prepare", 8, f"The vzdump run this session prepared on node {node} before the server stopped never started"
        )
        return None
    emit("prepare", 8, f"Found vzdump task {upid} on node {node}, which this session started before the server stopped")
    return {**earlier_run, "upid": upid, "started_at": utc_now()}


def _by_name_chain(repository: dict[str, Any], vm_name: str, vmid: str) -> Path:
    newest: tuple[str, Path] | None = None
    for point in catalog_records(BACKUPS):
        if point.get("repository_id") != repository.get("id") or str(point.get("vm_id") or "") != vmid:
            continue
        folder = _point_chain_folder(point)
        if folder is None or len(folder.parts) != 1:
            continue
        created = str(point.get("created_at") or "")
        if newest is None or created > newest[0]:
            newest = (created, folder)
    return newest[1] if newest else Path(safe_path_component(vm_name, fallback="vm"))


def _resumed_chain(task: dict[str, Any], repository: dict[str, Any], vm_name: str, vmid: str) -> Path:
    from ...services.backup_catalog import _recorded_chain_folder

    recorded = _recorded_chain_folder(task, repository)
    return Path(*recorded) if recorded else _by_name_chain(repository, vm_name, vmid)


def _taken_from_repository(
    task_id: str, reported: dict[str, Any], run: dict[str, Any], progress_callback: ProgressCallback
) -> dict[str, Any]:
    """What a session reports once its restore point is registered from the finished backup the repository holds.

    Its vzdump task is not followed again: the run that wrote the manifest saw it end.
    """
    from ...services.backup_catalog import finished_backup_message

    message = finished_backup_message(reported)
    logger.warning("Proxmox VE backup session %s: %s", task_id, message)
    try:
        _emit(progress_callback, "finalize", 98, message)
    except TaskStopRequested:
        pass
    return {**reported, "worker_mode": WORKER_MODE, "snapshot_removed": True, "pve_run": dict(run), "warnings": []}


def _left_unchecked(repository: dict[str, Any], abr_path: str, reason: str) -> str:
    from ...services.backup_catalog import unchecked_backup_message

    said = unchecked_backup_message(repository, abr_path, reason)
    return f"After the server restarted, {said}"


def _no_disks_message(vmid: str, vm_name: str, config: Mapping[str, Any]) -> str:
    if vm_disks(vmid, config):
        return f"VM {vm_name} ({vmid}) has no disk vzdump backs up: each is marked backup=0"
    if config.get("lock"):
        return f"{vm_name} ({vmid}) is locked ({config['lock']}) by PVE and has no disks while it is"
    return f"VM {vm_name} ({vmid}) has no disks to back up"


def run_pve_backup(task: dict[str, Any], progress_callback: ProgressCallback = None) -> dict[str, Any]:
    start_time = time.time()
    hypervisor = _hypervisor(task)
    vm_resource = _target(task)
    vmid = str(vm_resource.get("external_id") or "")
    vm_name = str(vm_resource.get("name") or vmid)
    task_id = str(task.get("id") or "")
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    existing = task.get("result") if isinstance(task.get("result"), dict) else {}
    earlier_run = existing.get("pve_run") if isinstance(existing.get("pve_run"), dict) else {}
    resumed = earlier_run if earlier_run.get("upid") else None
    # The server stopped after the session prepared its vzdump run and before it recorded the task's UPID.
    unrecorded = resumed is None and earlier_run.get("state") == STARTING

    try:
        compression_level = _resolve_compression_level(parameters)
        encryption_algorithm, encryption_key = _resolve_encryption_settings(parameters)
    except VCenterBackupError as exc:
        raise PveBackupError(str(exc)) from exc
    resolved_backup_type = str(
        parameters.get("resolved_backup_type") or existing.get("resolved_backup_type") or "ActiveFull"
    )
    resolved_backup_reason = str(
        parameters.get("resolved_backup_reason") or existing.get("resolved_backup_reason") or "FirstRun"
    )
    job_mode = resolve_job_backup_mode(task, parameters)
    incremental = job_mode == "incremental" if job_mode is not None else resolved_backup_type == "Incremental"
    if encryption_changed_since_last_backup(task, parameters):
        incremental = False
        resolved_backup_type, resolved_backup_reason = "ActiveFull", "EncryptionKeyChanged"

    repository = _resolve_repository(task)
    if repository is None:
        raise PveBackupError("The repository of this job is no longer registered")
    destination_root, task_root, abr_path = _resolve_backup_storage_layout(
        task=task,
        vm_name=vm_name,
        parameters=parameters,
        repository=repository,
        vm_external_id=vmid,
        parent=bound_parent_point(parameters) if incremental else None,
        chain=_resumed_chain(task, repository, vm_name, vmid) if resumed is not None or unrecorded else None,
    )
    abr_path = str(abr_path)
    _make_task_root(repository, task_root)
    if progress_callback is not None:
        try:
            progress_callback({"updated_at": utc_now(), "log_entry": False, "backup_root": str(task_root)})
        except TaskStopRequested:
            pass
    # The server lost how this session ended. The repository tells whether its backup is finished there, and when it
    # cannot tell, nothing the session wrote is removed.
    unchecked = ""
    if resumed is not None or unrecorded:
        finished = catalog_events.session_left_open({**task, "result": {**existing, "backup_root": str(task_root)}})
        if finished is not None and isinstance(finished.get("result"), dict):
            return _taken_from_repository(task_id, finished["result"], earlier_run, progress_callback)
        if finished is not None:
            unchecked = _left_unchecked(repository, abr_path, str(finished.get("unknown") or ""))
            logger.warning("Proxmox VE backup session %s: %s", task_id, unchecked)
    if resumed is None and not unrecorded:
        _remove_left_session_data(task, repository, progress_callback)
    previous_point, previous = _previous_manifest(parameters=parameters, vm_name=vm_name, vm_id=vmid)
    warnings: list[str] = []
    written: list[str] = []
    stop = {"requested": False}
    left_on_node = ""

    def emit(stage: str, progress: int, message: str, **extra: object) -> None:
        try:
            level = extra.pop("log_level", None)
            if level == "warn":
                warnings.append(message)
                _warn(progress_callback, stage, progress, message, **extra)
            else:
                _emit(progress_callback, stage, progress, message, **({"log_level": level} if level else {}), **extra)
        except TaskStopRequested:
            stop["requested"] = True

    def stopped() -> bool:
        return stop["requested"] or cancel_requested(task_id)

    try:
        hypervisor_id = str(hypervisor.get("id") or "")
        with PveNode.from_record(hypervisor, reload=lambda: HYPERVISORS.get(hypervisor_id)) as cluster:
            if unrecorded:
                resumed = _find_unrecorded(cluster, earlier_run, vmid, task_id, emit)
                if resumed is None:
                    _remove_left_session_data(task, repository, progress_callback)
            located = cluster.locate_vm(vmid)
            node = str((resumed or {}).get("node") or located.get("node") or "")
            located["status"] = cluster.vm_state(node, vmid) or located.get("status")
            config = cluster.vm_config(node, vmid)
            vm_name = str(config.get("name") or located.get("name") or vm_name)
            current_uuid = smbios_uuid(config.get("smbios1"))
            replaced = None if resumed is not None else replaced_vm(str(task.get("job_id") or ""), vmid, current_uuid)
            if replaced is not None:
                raise PveBackupError(replaced_vm_message(vmid, vm_name, node, current_uuid, *replaced))
            if parameters.get("parent_point_id") and resumed is None and not unrecorded:
                emit("prepare", 8, continues_chain_message(parameters["parent_point_id"], parameters.get("parent_task_id")))
            disks = [disk for disk in vm_disks(vmid, config) if disk["backup"]]
            if not disks:
                raise PveBackupError(_no_disks_message(vmid, str(config.get("name") or vm_resource.get("name") or vm_name), config))
            _size_unsized_disks(cluster, node, vmid, vm_name, disks)
            written = [backup_name(disk["drive"]) for disk in disks]
            firewall_digest = cluster.firewall_digest(node, vmid)
            if resumed is None:
                unchanged = _unchanged_session(
                    task=task,
                    cluster=cluster,
                    located=located,
                    node=node,
                    vmid=vmid,
                    vm_name=vm_name,
                    config=config,
                    firewall_digest=firewall_digest,
                    previous=previous,
                    previous_point=previous_point,
                    incremental=incremental,
                    repository=repository,
                    abr_path=abr_path,
                    task_root=task_root,
                    destination_root=destination_root,
                    encryption_key=encryption_key,
                    encryption_algorithm=encryption_algorithm,
                    compression_level=compression_level,
                    written=written,
                    warnings=warnings,
                    emit=emit,
                    start_time=start_time,
                )
                if unchanged is not None:
                    return unchanged
            guest_network = cluster.reported_guest_network(node, vmid, config, located["status"])
            node_address = str(cluster.access.node(node).get("address") or node)
            run_repository, secrets = node_repository(repository, abr_path, node_address)
            if encryption_key:
                secrets["key"] = encryption_key
            shell = cluster.shell(node)
            lock = _node_lock(str(hypervisor.get("id")), node)
            waiting = (
                f"Waiting for another backup on node {node} to end: Proxmox VE allows one VM backup at a time on a node"
            )
            if not _acquire_node(lock, stopped, lambda: emit("prepare", 8, waiting)):
                raise TaskStopRequested("Session stop requested")
            try:
                offer: SecretsOffer | None = None
                if resumed is None:
                    if stopped():
                        raise TaskStopRequested("Session stop requested")
                    upid, run_id, offer = _start(
                        task=task,
                        cluster=cluster,
                        shell=shell,
                        node=node,
                        vmid=vmid,
                        vm_name=vm_name,
                        disks=disks,
                        previous=previous,
                        incremental=incremental,
                        run_repository=run_repository,
                        secrets=secrets,
                        compression_level=compression_level,
                        repository=repository,
                        located=located,
                        task_root=task_root,
                        emit=emit,
                        progress_callback=progress_callback,
                    )
                    log_start = 0
                    run_storage = cluster.access.storage
                else:
                    upid, run_id = str(resumed["upid"]), str(resumed.get("run_id") or task_id)
                    log_start = int(resumed.get("log_lines") or 0)
                    # An earlier version left the storage out of the record of a run it had just started. Only the
                    # start of a run moves an inventory to a storage of its own, so the run is on its present one.
                    run_storage = str(resumed.get("storage") or cluster.access.storage)
                    emit("prepare", 15, f"Following vzdump task {upid} on node {node} again after the server restarted")
                run_state: dict[str, Any] = {
                    "upid": upid,
                    "node": node,
                    "vmid": vmid,
                    "run_id": run_id,
                    "storage": run_storage,
                    "started_at": str((resumed or {}).get("started_at") or utc_now()),
                    "power_state": str((resumed or {}).get("power_state") or located.get("status") or ""),
                }
                held = _volume_data_bytes(cluster, node, vmid, disks)
                log = TaskLog(
                    {drive_device(disk["drive"]): int(disk["capacity_bytes"]) for disk in disks},
                    emit,
                    held={drive_device(disk["drive"]): held[disk["datastore_path"]] for disk in disks if disk["datastore_path"] in held},
                    # The nodes write an S3 repository's objects straight to the bucket: nothing here to measure.
                    measure_stored=None if is_s3_repository(repository) else lambda: _dir_size_bytes(task_root),
                )
                log.lines = log_start
                errors: list[str] = []
                known = log_start == 0 or isinstance((resumed or {}).get("quiesce"), dict)
                quiesce: dict[str, Any] = dict((resumed or {}).get("quiesce") or {})
                if known:
                    run_state["quiesce"] = quiesce
                task_stop = TaskStop(cluster.api, shell, upid, vmid, run_id, emit, log.progress, storage=run_storage)
                # A task followed again after a restart has started on the VM: its early lines are behind.
                task_stop.started = log_start > 0

                lock_wait: dict[str, float] = {}

                def lock_line(text: str) -> None:
                    if _GLOBAL_LOCK_WAIT in text and "since" not in lock_wait:
                        lock_wait["since"] = _task_started_at(upid) if resumed else time.time()
                        holders = lock_holders_or_none(cluster.api, node, upid)
                        emit("prepare", 15, lock_wait_message(vmid, node, holders))
                    elif _GLOBAL_LOCK_GOT in text and "since" in lock_wait and "got" not in lock_wait:
                        lock_wait["got"] = time.time()
                        waited = max(0.0, lock_wait["got"] - lock_wait["since"])
                        emit("prepare", 15, lock_got_message(vmid, node, waited))

                if resumed:
                    try:
                        early = cluster.api.task_log(upid, 0, limit=_LOCK_LINES)
                    except PveApiError as exc:
                        logger.warning("Could not read the start of vzdump task %s again: %s", upid, exc)
                        early = []
                    if any(_GLOBAL_LOCK_GOT in line for line in early):
                        lock_wait.update(since=0.0, got=0.0)
                    elif any(_GLOBAL_LOCK_WAIT in line for line in early):
                        lock_line(_GLOBAL_LOCK_WAIT)

                def on_line(text: str) -> None:
                    task_stop.line(text)
                    lock_line(text)
                    before = dict(quiesce)
                    freeze_failed = quiesce_line(quiesce, text)
                    if text.startswith(("ERROR:", "TASK ERROR:")) and not freeze_failed:
                        errors.append(text.split(":", 1)[1].strip())
                    log.line(text)
                    if log.lines % 50 == 0 or (known and quiesce != before):
                        _record_run(
                            progress_callback,
                            {**run_state, **({"quiesce": dict(quiesce)} if known else {}), "log_lines": log.lines},
                        )

                try:
                    status = cluster.api.wait_task(
                        upid, on_log=on_line, on_poll=log.tick, should_stop=stopped, stop=task_stop, log_start=log_start
                    )
                except Exception:
                    left_on_node = _lost_run(run_state, task_stop, progress_callback)
                    raise
                run_state.update(
                    {"finished_at": utc_now(), "vzdump_ok": task_succeeded(status), "log_lines": log.lines}
                )
                _record_run(progress_callback, run_state)
                # Under the node's lock, before the run files go: the helper reads the storages from the run file. A
                # task that never started on the VM did not lock it: a lock there is another backup's.
                if (task_stop.killed or task_killed(status)) and task_stop.started:
                    froze = quiesce.get("freeze") == "issued" or not known
                    left_on_node = clean_backup(shell, node, vmid, froze, emit, run_storage)
            finally:
                if offer is not None:
                    offer.close()
                lock.release()
            # The result file stays on the node until the session is registered or discarded: a server that stops
            # in between reads it again when it follows the task once more.
            try:
                result = _read_result(shell, vmid, run_id, run_storage)
                for warning in [] if stopped() else disks_stopped_by_another(result):
                    emit(
                        "transfer",
                        log.progress(),
                        warning,
                        log_level="warn",
                        warning={"code": "disk_stopped", "message": warning, "vm_name": vm_name},
                    )
                registered = _register(
                    task=task,
                    status=status,
                    result=result,
                    errors=errors,
                    disks=disks,
                    config=config,
                    guest_network=guest_network,
                    located=located,
                    firewall_digest=firewall_digest,
                    node=node,
                    vmid=vmid,
                    vm_name=vm_name,
                    upid=upid,
                    cluster=cluster,
                    repository=repository,
                    abr_path=abr_path,
                    task_root=task_root,
                    destination_root=destination_root,
                    previous=previous,
                    previous_point=previous_point,
                    incremental=incremental,
                    resolved_backup_reason=resolved_backup_reason,
                    compression_level=compression_level,
                    encryption_algorithm=encryption_algorithm,
                    parameters=parameters,
                    warnings=warnings,
                    written=written,
                    stopped=stopped,
                    emit=emit,
                    quiesce=dict(run_state["quiesce"]) if isinstance(run_state.get("quiesce"), dict) else None,
                    power_state=str(run_state.get("power_state") or ""),
                    share=str((run_repository.get("smb") or {}).get("share") or ""),
                    storage=run_storage,
                )
            finally:
                _remove_run_files(shell, vmid, run_storage)

        if errors and not stopped():
            emit(
                "finalize",
                97,
                f"vzdump reported errors although the backup of {vm_name} completed: {'; '.join(errors[:3])}",
                log_level="warn",
            )
        immutability_generation = _object_lock_plan(task, repository, emit)
        duration = time.time() - start_time
        summary = (
            f"Proxmox VE backup of {vm_name} completed: {registered['backup_mode']} backup of "
            f"{registered['disk_count']} disk(s), read {_gib(registered['processed_bytes'])}, stored "
            f"{_gib(registered['transferred_bytes'])}"
            + (f" (compression ratio {registered['compression_ratio']})" if registered["compression_ratio"] else "")
            + f" in {duration:.1f}s"
            + (f", {len(warnings)} warning(s)" if warnings else "")
        )
        logger.info("Session %s: %s", task_id, summary)
        emit("finalize", 98, summary)
        return {
            **registered,
            "operation": "backup",
            "worker_mode": WORKER_MODE,
            "snapshot_removed": True,
            "stop_requested_after_completion": stopped(),
            "pve_run": run_state,
            "immutability_generation": immutability_generation,
            "duration_seconds": round(duration, 3),
            "warnings": warnings,
            "finished_at": utc_now(),
        }
    except TaskStopRequested:
        if unchecked:
            raise TaskStopRequested(f"Session stop requested. {unchecked}") from None
        logger.info("Proxmox VE backup session %s of VM %s stopped; discarding what it had written", task_id, vm_name)
        message = _stopped(progress_callback, repository, abr_path, written, task_root, destination_root)
        raise TaskStopRequested(message + (f". {left_on_node}" if left_on_node else "")) from None
    except Exception as exc:
        logger.exception(
            "Proxmox VE backup session %s of VM %s (%s) failed after %.1fs",
            task_id,
            vm_name,
            vmid,
            time.time() - start_time,
        )
        if unchecked:
            raise PveBackupError(f"{str(exc).rstrip('. ')}. {unchecked}") from exc
        if isinstance(exc, PveRepositoryUnusable):
            written = []
        stranded, reason = _discard_session(repository, abr_path, written, task_root, destination_root)
        if reason:
            _record_left_data(progress_callback, repository, task_root, reason, warn=True)
        left = [note for note in (left_on_node, _left_in_bucket(repository, abr_path, written, stranded)) if note]
        wrapped = isinstance(exc, (PveError, PveApiError, SshError, PveSetupError))
        if wrapped or (left and isinstance(exc, PveBackupError)):
            raise PveBackupError(". ".join([str(exc), *left])) from exc
        raise


def _register(
    *,
    task: dict[str, Any],
    status: dict[str, Any],
    result: dict[str, Any] | None,
    errors: list[str],
    disks: list[dict[str, Any]],
    config: dict[str, Any],
    guest_network: dict[str, Any],
    located: dict[str, Any],
    firewall_digest: str,
    node: str,
    vmid: str,
    vm_name: str,
    upid: str,
    cluster: PveNode,
    repository: dict[str, Any],
    abr_path: str,
    task_root: Path,
    destination_root: Path,
    previous: dict[str, Any] | None,
    previous_point: dict[str, Any] | None,
    incremental: bool,
    resolved_backup_reason: str,
    compression_level: int,
    encryption_algorithm: Any,
    parameters: dict[str, Any],
    warnings: list[str],
    written: list[str],
    stopped: Callable[[], bool],
    emit: Callable[..., None],
    quiesce: dict[str, Any] | None = None,
    power_state: str = "",
    share: str = "",
    storage: str = SHARED_STORAGE,
) -> dict[str, Any]:
    """Writes the manifest of a run that succeeded and returns what the session result reports of it.

    A run that ended well is kept even when a stop came too late for it: PVE has moved the bitmaps on with it.
    """
    if not task_succeeded(status) or result is None or result.get("status") != "ok":
        if stopped():
            raise TaskStopRequested("Session stop requested")
        message = _failure(vmid, node, status, result, errors)
        if _LOCK_TIMEOUT in message:
            raise PveBackupError(lock_timeout_message(vmid, node, lock_holders_or_none(cluster.api, node, upid)))
        message = lost_share_message(node, share, message) or lost_s3_message(node, repository, message) or message
        # In lock mode a refused share often shows only as a mount or write error: find the cause as the host.
        problem = session_lock.host_access_problem(repository, task_root)
        raise PveBackupError(f"{message}. The cause: {problem}" if problem else message)
    for warning in result.get("warnings") or []:
        emit("finalize", 88, f"The provider warned: {warning}", log_level="warn")
    consistency, consistency_reason, consistency_warning = backup_consistency(
        quiesce, running=power_state != "stopped", agent=config.get("agent"), vm_name=vm_name, vmid=vmid
    )
    if consistency_warning:
        emit(
            "finalize",
            88,
            consistency_warning,
            log_level="warn",
            warning={"code": "crash_consistent", "message": consistency_warning, "vm_name": vm_name},
        )
    elif consistency == "filesystem":
        emit("finalize", 88, f"The guest agent froze the file systems of {vm_name} for the backup: it is file-system consistent")
    elif consistency_reason == "vm_not_running":
        emit("finalize", 88, f"{vm_name} was not running, so nothing changed its disks during the backup")
    outputs = disk_outputs(result, disks, repository, abr_path)
    lost = [
        output["drive"]
        for output in outputs
        if output.get("bitmap_requested") == "use" and output["store_mode"] == "full"
    ]
    if lost:
        emit(
            "finalize",
            88,
            f"PVE no longer had the dirty bitmap of {', '.join(lost)}, since the VM was restarted, stopped or migrated "
            "after the previous backup, so they were backed up in full",
            log_level="warn",
        )
    resolved_backup_type, resolved_backup_reason, incremental = session_kind(
        outputs, incremental, resolved_backup_reason
    )
    total_read = sum(output["logical_bytes"] for output in outputs)
    total_stored = sum(output["stored_bytes"] for output in outputs)
    emit(
        "finalize", 90, f"Writing the manifest of {vm_name}", processed_bytes=total_read, transferred_bytes=total_stored
    )
    vm_config = {
        **restore_metadata(vmid, vm_name, node, config),
        "guest_config": result.get("guest_config"),
        "firewall_config": result.get("firewall_config"),
        "highly_available": in_ha(located),
        "guest_network": guest_network,
    }
    pve_details = {
        "task_id": str(task.get("id") or ""),
        "upid": upid,
        "node": node,
        "storage": storage,
        "archive": result.get("archive"),
        "provider_version": result.get("provider_version"),
        "config_digest": str(config.get("digest") or ""),
        "firewall_digest": firewall_digest,
        "power_state": str(located.get("status") or ""),
    }
    backup_mode = "incremental" if incremental else "full"
    base_point_id = (
        str(parameters.get("parent_point_id") or "") or None if incremental and previous is not None else None
    )
    compression_ratio = _compression_ratio(total_read, total_stored)
    storage_mode = "s3" if is_s3_repository(repository) else "local"
    reported = {
        "hypervisor_kind": HYPERVISOR_KIND,
        "vm_name": vm_name,
        "vm_external_id": vmid,
        "backup_mode": backup_mode,
        "resolved_backup_type": resolved_backup_type,
        "resolved_backup_reason": resolved_backup_reason,
        "parent_point_id": base_point_id,
        "incremental": incremental,
        "differential": False,
        "pve": pve_details,
        "backup_root": str(task_root),
        "repository_id": str(repository.get("id") or ""),
        "repository_type": storage_mode,
        "storage_mode": storage_mode,
        "repository_storage_path": abr_path,
        "vm_config": vm_config,
        "disk_count": len(outputs),
        "disks": outputs,
        "compression_level": compression_level,
        "encryption_enabled": bool(encryption_algorithm),
        "encryption_algorithm": encryption_algorithm,
        "service_type": f"Proxmox VE {cluster.get_service_type()}",
        "cluster_name": cluster.cluster_name,
        "processed_bytes": total_read,
        "transferred_bytes": total_stored,
        "logical_bytes": total_read,
        "compression_ratio": compression_ratio,
        "consistency": consistency,
        "consistency_reason": consistency_reason,
    }
    manifest = {
        **reported,
        "format_version": 1,
        "operation": "vm-backup",
        "task_id": str(task.get("id") or ""),
        "hypervisor_id": str(task.get("hypervisor_id") or ""),
        "job_id": str(task.get("job_id") or ""),
        "cbt_enabled": True,
        "snapshot_name": "",
        "snapshot_moref": "",
        "warnings": warnings,
        "created_at": utc_now(),
    }
    reported.update(
        _write_manifest(
            task,
            manifest,
            repository,
            abr_path,
            task_root,
            destination_root,
            written,
            previous_point if incremental else None,
            emit,
        )
    )
    reported["session_lock"] = _lock_session(repository, task_root, emit, vm_name)
    return reported


# ---- a stopped VM that has not run --------------------------------------------------------------------------------

SKIP_PARAMETER = "pve_unchanged_stopped_vm"
SKIP_CHOICES = ("skip", "full")


def unchanged_reason(
    previous: dict[str, Any],
    located: dict[str, Any],
    node: str,
    vmid: str,
    config_digest: str,
    firewall_digest: str,
    tasks: list[dict[str, Any]],
) -> str | None:
    """Why a stopped VM may have changed since the chain's last vzdump run, or None when it cannot have.

    It cannot have when it was stopped for that run and is on the same node, its configuration and firewall settings
    are as they were, and the node's task history since that run holds that run and no task of the VM other than
    vzdump: starting, migrating, rolling back, restoring or moving a disk each leave a task, from the shell too.
    """
    pve = previous.get("pve") if isinstance(previous.get("pve"), dict) else {}
    upid = str(pve.get("upid") or "")
    if not upid:
        return "its previous backup records no vzdump run to compare with"
    if pve.get("power_state") != "stopped":
        return "it was running when its previous backup was taken"
    if str(pve.get("node") or "") != node:
        return f"it moved from node {pve.get('node')} to node {node} since its previous backup"
    if not pve.get("config_digest") or pve.get("firewall_digest") is None:
        return "its previous backup recorded no digest of its configuration and firewall settings"
    if pve.get("config_digest") != config_digest:
        return "its configuration changed since its previous backup"
    if pve.get("firewall_digest") != firewall_digest:
        return "its firewall settings changed since its previous backup"
    if upid not in {str(item.get("upid") or "") for item in tasks}:
        return f"the task history of node {node} no longer reaches back to its previous backup"
    others = sorted(
        {str(item.get("type")) for item in tasks if str(item.get("id") or "") == vmid and item.get("type") != "vzdump"}
    )
    if others:
        return f"the node's task history shows {', '.join(others)} since its previous backup"
    return None


def _unchanged_session(
    *,
    task: dict[str, Any],
    cluster: PveNode,
    located: dict[str, Any],
    node: str,
    vmid: str,
    vm_name: str,
    config: dict[str, Any],
    firewall_digest: str,
    previous: dict[str, Any] | None,
    previous_point: dict[str, Any] | None,
    incremental: bool,
    repository: dict[str, Any],
    abr_path: str,
    task_root: Path,
    destination_root: Path,
    encryption_key: str,
    encryption_algorithm: Any,
    compression_level: int,
    written: list[str],
    warnings: list[str],
    emit: Callable[..., None],
    start_time: float,
) -> dict[str, Any] | None:
    """A stopped VM that has not run since the chain's last vzdump run gets a restore point with no changes, an
    empty incremental of each disk, instead of a vzdump run, which reads a stopped VM's disks in full every time.

    Returns the session's result, or None when vzdump has to run.
    """
    if not incremental or previous is None or located.get("status") != "stopped":
        return None
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    if str(parameters.get(SKIP_PARAMETER) or "skip").strip().lower() != "skip":
        emit("prepare", 9, f"VM {vm_name} is stopped, and this job backs up stopped VMs with vzdump every time")
        return None
    pve = previous.get("pve") if isinstance(previous.get("pve"), dict) else {}
    try:
        since = Upid.parse(str(pve.get("upid") or "")).starttime
    except ValueError:
        since = None
    tasks = cluster.api.tasks(node, vmid=vmid, since=since, source="all", limit=1000) if since is not None else []
    reason = unchanged_reason(previous, located, node, vmid, str(config.get("digest") or ""), firewall_digest, tasks)
    if reason is not None:
        emit(
            "prepare",
            9,
            f"VM {vm_name} is stopped, but {reason}, so vzdump backs it up: in full, since PVE keeps no dirty bitmap "
            "for a VM that is not running",
        )
        return None
    previous_disks = [disk for disk in previous.get("disks") or [] if isinstance(disk, dict)]
    emit(
        "prepare",
        10,
        f"VM {vm_name} has not run since its backup in session {previous.get('task_id')}: node {node}"
        f"{_of_cluster(cluster)} has run only "
        "backups of it since, and its configuration and firewall settings are unchanged. Recording a restore point "
        f"without changes for its {len(previous_disks)} disk(s) instead of reading them again",
    )
    written[:] = []
    outputs = []
    for index, disk in enumerate(previous_disks, start=1):
        name = str(disk.get("abr_backup_name") or "")
        common, (parent, child) = chain_source_names([str(disk.get("abr_path") or ""), abr_path], [name, name])
        args = [
            "empty",
            *disk_tool_storage_args(repository, abr_path=common),
            "--name",
            child,
            "--parent",
            parent,
            *disk_tool_immutability_args(repository, takes_retention_till=disk_tool_supports_retention_till),
        ]
        if encryption_key:
            args += ["--key", encryption_key]
        written.append(name)
        try:
            outcome = run_disk_tool_json(args, timeout=300)
        except StorageToolError as exc:
            raise PveBackupError(
                f"Recording disk {disk.get('drive') or name} of {vm_name} without changes failed: {exc}"
            ) from exc
        stored = int(outcome.get("stored_data_size") or 0)
        outputs.append(
            {
                **disk,
                "index": index,
                "abr_path": abr_path,
                "abr_backup_name": name,
                "store_mode": "incremental",
                "empty": True,
                "bitmap_requested": None,
                "bitmap_granted": None,
                "previous_change_id": str(disk.get("change_id") or ""),
                "logical_bytes": 0,
                "stored_bytes": stored,
                "compression_ratio": None,
                **reported_index_digest(outcome),
            }
        )
        emit(
            "transfer",
            15 + int(70 * index / max(len(previous_disks), 1)),
            f"{disk.get('drive') or name}: no changes recorded",
        )
    storage_mode = "s3" if is_s3_repository(repository) else "local"
    total_stored = sum(output["stored_bytes"] for output in outputs)
    pve_details = {**pve, "unchanged_since": str(previous.get("task_id") or "")}
    reported = {
        "hypervisor_kind": HYPERVISOR_KIND,
        "vm_name": vm_name,
        "vm_external_id": vmid,
        "backup_mode": "incremental",
        "resolved_backup_type": "Incremental",
        "resolved_backup_reason": "StandardIncremental",
        "parent_point_id": str(parameters.get("parent_point_id") or "") or None,
        "incremental": True,
        "differential": False,
        "unchanged": True,
        "consistency": "crash",
        "consistency_reason": "vm_not_running",
        "pve": pve_details,
        "backup_root": str(task_root),
        "repository_id": str(repository.get("id") or ""),
        "repository_type": storage_mode,
        "storage_mode": storage_mode,
        "repository_storage_path": abr_path,
        "vm_config": previous.get("vm_config"),
        "disk_count": len(outputs),
        "disks": outputs,
        "compression_level": compression_level,
        "encryption_enabled": bool(encryption_algorithm),
        "encryption_algorithm": encryption_algorithm,
        "service_type": f"Proxmox VE {cluster.get_service_type()}",
        "cluster_name": cluster.cluster_name,
        "processed_bytes": 0,
        "transferred_bytes": total_stored,
        "logical_bytes": 0,
        "compression_ratio": None,
    }
    manifest = {
        **reported,
        "format_version": 1,
        "operation": "vm-backup",
        "task_id": str(task.get("id") or ""),
        "hypervisor_id": str(task.get("hypervisor_id") or ""),
        "job_id": str(task.get("job_id") or ""),
        "cbt_enabled": True,
        "snapshot_name": "",
        "snapshot_moref": "",
        "warnings": warnings,
        "created_at": utc_now(),
    }
    reported.update(
        _write_manifest(
            task, manifest, repository, abr_path, task_root, destination_root, written, previous_point, emit
        )
    )
    reported["session_lock"] = _lock_session(repository, task_root, emit, vm_name)
    immutability_generation = _object_lock_plan(task, repository, emit)
    duration = time.time() - start_time
    summary = (
        f"Proxmox VE backup of {vm_name} completed: VM not run since its previous backup, restore point without "
        f"changes for {len(outputs)} disk(s) in {duration:.1f}s"
    )
    logger.info("Session %s: %s", task.get("id"), summary)
    emit("finalize", 98, summary)
    return {
        **reported,
        "operation": "backup",
        "worker_mode": WORKER_MODE,
        "snapshot_removed": True,
        "stop_requested_after_completion": False,
        "immutability_generation": immutability_generation,
        "duration_seconds": round(duration, 3),
        "warnings": warnings,
        "finished_at": utc_now(),
    }


def _start(
    *,
    task: dict[str, Any],
    cluster: PveNode,
    shell: NodeShell,
    node: str,
    vmid: str,
    vm_name: str,
    disks: list[dict[str, Any]],
    previous: dict[str, Any] | None,
    incremental: bool,
    run_repository: dict[str, Any],
    secrets: dict[str, str],
    compression_level: int,
    repository: dict[str, Any],
    located: dict[str, Any],
    task_root: Path,
    emit: Callable[..., None],
    progress_callback: ProgressCallback,
) -> tuple[str, str, SecretsOffer | None]:
    """Has the node check the repository, writes the run file, has the node helper offer the secrets, and starts vzdump;
    returns the task's UPID, the run ID and the offer, which the caller closes when the task has ended."""
    task_id = str(task.get("id") or "")
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    version = ensure_package(
        shell,
        node,
        package_path(),
        lambda message: emit("prepare", 9, message),
        lambda message: emit(
            "prepare",
            9,
            message,
            log_level="warn",
            warning={"code": "helper_mismatch", "message": message, "vm_name": vm_name},
        ),
    )
    emit(
        "prepare",
        10,
        f"VM {vm_name} ({vmid}) is {located.get('status')} on node {node}{_of_cluster(cluster)}, which has abr-pve-backup "
        f"{version}",
    )

    moved = own_storage(cluster, shell, str(task.get("hypervisor_id") or ""))
    if moved:
        emit("prepare", 10, moved)
    own_user = "" if cluster.access.storage == SHARED_STORAGE else cluster.access.token_id
    other = running_vzdump(cluster.api, node, vmid, own_user)
    if other:
        raise PveBackupError(
            f"vzdump task {other} of VM {vm_name} ({vmid}) still runs on node {node}: a run a session of this server "
            "lost, or another backup server's. Its run files have the names this backup's would get, so back the VM "
            "up again once it has ended"
        )

    # PVE keeps no dirty bitmap for a VM that is not running: vzdump runs it only for the backup.
    running = str(located.get("status") or "") != "stopped"
    if incremental and previous is not None and running:
        # The vzdump run the previous point rests on: a point without changes keeps the details of that run.
        previous_pve = previous.get("pve") if isinstance(previous.get("pve"), dict) else {}
        chained = str(previous_pve.get("task_id") or previous.get("task_id") or "")
        unread = "could not be checked against the earlier sessions of the VM: the catalog database did not answer"
        why = ""
        try:
            last = last_vzdump_task(str(task.get("hypervisor_id") or ""), vmid, task_id)
        except PyMongoError:
            last, why = None, unread
        # A point made before servers had storages of their own went to the shared one.
        chained_storage = str(previous_pve.get("storage") or SHARED_STORAGE)
        if chained and chained_storage != cluster.access.storage:
            incremental = False
            emit(
                "prepare",
                11,
                f"The previous backup of {vm_name} went to the storage {chained_storage}, and PVE keeps a VM's dirty "
                f"bitmaps per storage: this first backup to {cluster.access.storage} is a full",
            )
        elif chained and last and last != chained:
            incremental = False
            emit(
                "prepare",
                11,
                f"The dirty bitmaps of VM {vm_name} moved on with session {last}, which is not part of this chain, so "
                "every disk is backed up in full",
                log_level="warn",
            )
        elif chained:
            try:
                unseen = [] if why else unseen_runs(
                    cluster.api, str(task.get("hypervisor_id") or ""), vmid, chained, task_id, node, own_user
                )
                if unseen:
                    why = f"may have moved on with vzdump runs this server did not see end: {'; '.join(unseen)}"
            except PyMongoError:
                why = unread
            except PveApiError as exc:
                why = f"could not be checked against the vzdump runs of the VM since this chain's last one: {exc}"
            if why:
                incremental = False
                emit(
                    "prepare",
                    11,
                    f"The dirty bitmaps of VM {vm_name} {why}. So every disk is backed up in full",
                    log_level="warn",
                )
    elif incremental and previous is None:
        emit("prepare", 11, f"No earlier backup of {vm_name} to chain onto; taking a full backup")
    bitmaps = disk_bitmaps(disks, previous if incremental else None, incremental and running)
    emit(
        "prepare",
        12,
        f"Backing up {len(disks)} disk(s) of {vm_name}: "
        + ", ".join(
            f"{disk['drive']} {disk['datastore_path']} ({_gib(disk['capacity_bytes'])}, "
            f"bitmap {bitmaps[disk['drive']]})"
            for disk in disks
        ),
    )

    images = [dict(item) for item in cluster.api.get(f"/nodes/{node}/storage", content="images", enabled=1) or []]
    fleecing = fleecing_storage(images, disks, str(parameters.get("pve_fleecing_storage") or ""))
    fleecing_info = next((item for item in images if str(item.get("storage")) == fleecing), {})
    refusal, warning = fleecing_room(
        fleecing_info,
        sum(int(disk.get("capacity_bytes") or 0) for disk in disks),
        fleecing_thick(cluster, fleecing_info),
        env_int("ALTASTOR_PVE_FLEECING_MIN_FREE_MIB") << 20,
    )
    if refusal:
        raise PveBackupError(refusal)
    if warning:
        emit("prepare", 13, warning, log_level="warn")
    problem = repository_problem(
        shell,
        node,
        run_repository,
        secrets,
        repository_name(repository),
        lambda message, **extra: emit("prepare", 14, message, **extra),
        repository,
        task_root,
    )
    if problem:
        raise PveRepositoryUnusable(problem)
    run = build_run_file(
        run_id=task_id,
        task_user=cluster.access.token_id,
        storage=cluster.access.storage,
        vmid=vmid,
        repository=run_repository,
        secrets=secrets,
        disks=disks,
        bitmaps=bitmaps,
        compression=compression_level,
        immutability=immutability_option(repository),
        now=datetime.now(timezone.utc),
        bandwidth_limit=parameters.get("pve_bandwidth_limit"),
        sizes=exported_sizes(disks, previous if incremental else None, bitmaps),
        fleecing_storage=fleecing,
        tool_timeout_seconds=_resolve_tool_timeout_seconds(parameters),
    )
    # The secrets stay out of the run file: the node helper keeps them in memory and hands them to the task alone. A
    # run without any says so with an empty set.
    offered = run.pop("secrets", None) or {}
    if not offered:
        run["secrets"] = {}
    base = run_base(vmid, cluster.access.storage)
    _remove_run_files(shell, vmid, cluster.access.storage)
    shell.helper.put_run(f"{base}.json", json.dumps(run, indent=2))
    offer = shell.helper.offer_secrets(base, offered) if offered else None
    _record_run(
        progress_callback,
        {
            "state": STARTING,
            "node": node,
            "vmid": vmid,
            "run_id": task_id,
            "storage": cluster.access.storage,
            "prepared_at": time.time(),
            "power_state": str(located.get("status") or ""),
        },
    )
    try:
        upid = cluster.api.start_task(
            f"/nodes/{node}/vzdump",
            vmid=vmid,
            storage=cluster.access.storage,
            mode="snapshot",
            remove=False,
            fleecing=f"enabled=1,storage={fleecing}",
            lockwait=lock_wait_minutes(),
            **{"notification-mode": "legacy-sendmail"},
        )
    except BaseException:
        if offer is not None:
            offer.close()
        shell.helper.remove_run(base)
        raise
    _record_run(
        progress_callback,
        {
            "upid": upid,
            "node": node,
            "vmid": vmid,
            "run_id": task_id,
            "storage": cluster.access.storage,
            "started_at": utc_now(),
            "power_state": str(located.get("status") or ""),
        },
    )
    limit = run["options"].get("bwlimit")
    emit(
        "transfer",
        15,
        f"Started vzdump task {upid} on node {node}, with fleecing images on {fleecing}"
        + (f", reading at most {limit} MiB/s, one disk at a time" if limit else ""),
    )
    return upid, task_id, offer


def _of_cluster(cluster: PveNode) -> str:
    name = cluster.cluster_name
    return f" of cluster {name}" if name else ""


def _object_lock_plan(task: dict[str, Any], repository: dict[str, Any], emit: Callable[..., None]) -> dict[str, Any] | None:
    repository_id = str(repository.get("id") or "")
    if repository_id not in REPOSITORIES:
        return None
    plan = _resolve_immutability_plan(task, REPOSITORIES[repository_id])
    if plan and plan.get("lock_days"):
        logger.info(
            "Proxmox VE backup session %s: Object Lock holds its data for %s day(s), until %s",
            task.get("id"),
            plan.get("lock_days"),
            plan.get("expires_at"),
        )
        mode = str((extract_s3_config(repository).get("immutability") or {}).get("mode") or "")
        emit(
            "finalize",
            97,
            f"Object Lock ({mode}) holds this backup for {plan.get('lock_days')} day(s), until "
            f"{plan.get('expires_at')}; it cannot be deleted before then",
        )
    return plan


def _lock_session(
    repository: dict[str, Any], task_root: Path, emit: Callable[..., None], vm_name: str
) -> dict[str, Any] | None:
    """Lock a written session against the host account; a lock that fails keeps the backup with a warning."""
    state = session_lock.lock_task_session(repository, task_root)
    warning = session_lock.lock_warning(state)
    if warning:
        emit(
            "finalize",
            96,
            warning,
            log_level="warn",
            warning={"code": "session_lock_failed", "message": warning, "vm_name": vm_name},
        )
    elif session_lock.lock_message(state):
        emit("finalize", 96, str(session_lock.lock_message(state)))
    return state


def _write_manifest(
    task: dict[str, Any],
    manifest: dict[str, Any],
    repository: dict[str, Any],
    abr_path: str,
    task_root: Path,
    destination_root: Path,
    written: list[str],
    parent: dict[str, Any] | None,
    emit: Callable[..., None],
) -> dict[str, Any]:
    """Stores the session's manifest through the disk tool and in the catalog, and flushes the session folder.

    Answers what the session result reports of it: the restore point's ID, its session folder, and whether the
    repository still owes the manifest.
    """
    point_id = session_manifests.new_point_id(task)
    completed = session_manifests.complete_manifest(
        manifest, task=task, repository=repository, abr_path=abr_path, point_id=point_id, parent=parent
    )
    session_lock.close_task_session(repository, task_root)
    state = session_manifests.write_session_manifest(repository, abr_path, completed, written)
    try:
        make_durable(task_root, up_to=destination_root)
    except OSError as exc:
        error = _out_of_space_error(repository, exc)
        if error is not None:
            raise error from exc
        raise PveBackupError(
            f"The backup was written but could not be flushed to stable storage in {task_root}: {exc}. It is not kept, "
            "so a crash cannot leave a restore point with empty files."
        ) from exc
    pending = session_manifests.pending_warning(state)
    if pending:
        vm_name = str(completed.get("vm_name") or "")
        emit("finalize", 92, pending["message"], log_level="warn", warning={**pending, **({"vm_name": vm_name} if vm_name else {})})
    return {"point_id": point_id, "session": completed.get("session") or "", **state}
