# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Restore a Proxmox VE VM from a restore point, as a new VM or in place.

1. Work out each disk's chain: its newest full backup up to the restore point, then the incrementals on top of it.
   The backups of one chain may lie in the folders of several sessions.
2. Prepare the guest configuration the backup recorded, from which PVE restores the VM: the new VM's name, the bridge
   of each network adapter and the storage of each disk.
3. Have the target node open the repository as the run will, so that one it cannot reach fails the restore before
   the source VM is stopped or a new VM is created. Write the run file /run/abr/restore-<vmid>-<ctime>.json on the
   node over SSH, and start the restore with the inventory's API token: as a new VM with new MAC addresses, or over the
   source VM, which is stopped first. The provider serves each disk's chain with nbdkit, and PVE copies it to a new
   volume with qemu-img.
4. Follow the task. A restore to a new VM that fails leaves an empty VM behind, which is destroyed. A task killed
   outright, by the OOM killer or kill -9, also leaves the kernel NBD devices it read from and the VM locked "create",
   which the inventory's token cannot remove; the node helper releases both first.
   A disk may take as long as it needs while its copy gets on. A task that copies nothing for too long is stopped as on
   a stop of the session, and the restore fails.

PVE removes the disks of a VM it restores over before it writes the restored ones, so a failed in-place restore
leaves that VM without them. The task runs in pvedaemon and does not depend on abr-core: its UPID is kept with the
session, so a session the server lost by a restart follows the same task again when it runs once more.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, NamedTuple
from urllib.parse import quote

from ...core import task_history
from ...core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    REPOSITORIES,
)
from ...core.progress_limits import flush_timeout_seconds, progress_timeout_seconds
from ...core.s3_diagnosis import without_create_hint
from ...core.server_defaults import env_int
from ...core.storage_tool import (
    DiskToolCorruptBackup,
    DiskToolUnreadData,
    StorageToolError,
    chain_source_names,
    condense_disk_tool_message,
    describe_bytes,
    s3_chain_read_settings,
    verify_disk_tool_backup,
)
from ...core.task_executor import TaskStopRequested, cancel_requested
from ...core.utils import utc_now
from ...services.backup_mode import restore_point_copied_at, restore_point_taken_at
from ...services.synthetic_full import starts_disk_chain
from ..vcenter.vcenter_backup import VCenterBackupError, _emit_progress, _resolve_tool_timeout_seconds
from ..vcenter.vcenter_restore import _resolve_point_chain
from .node_helper import SecretsOffer
from .pve import (
    PveError,
    PveNode,
    guest_config_identity_uid,
    guest_config_smbios_uuid,
    identity_uid,
    parse_property_string,
    room_shortfalls,
    shortfall_text,
    smbios_uuid,
    vm_disks,
    vm_name_problem,
    vm_network_adapters,
    volume_storage,
)
from .pve_api import PveApiError, task_error, task_succeeded
from .pve_backup import (
    PVE_RUN_FIELDS,
    RUN_FOLDER,
    STARTING,
    WORKER_MODE,
    PveBackupError,
    drive_device,
    find_started_task,
    node_repository,
    own_storage,
    repository_access_cause,
    repository_name,
    repository_problem,
    s3_refusal,
)
from .setup import SHARED_STORAGE, PveSetupError, ensure_package, package_path
from .ssh import NodeShell, SshError

logger = logging.getLogger(__name__)

HYPERVISOR_KIND = "proxmox-ve"
NEW_VM_ATTEMPTS = 3
STATE_WAIT_SECONDS = 60.0

ProgressCallback = Callable[[dict[str, object]], None] | None

_MAP_LINE = re.compile(r"^#qmdump#map:([^:\s]+):([^:\s]+):([^:\s]*):([^:\s]*):$")
_NET_LINE = re.compile(r"^(net\d+):\s*(\S+)\s*$")
_NAME_LINE = re.compile(r"^name:")


class PveRestoreError(RuntimeError):
    pass


def _emit(progress_callback: ProgressCallback, stage: str, progress: int, message: str, **extra: object) -> None:
    _emit_progress(progress_callback, stage, progress, message, worker_mode=WORKER_MODE, **extra)


def _gib(value: int | float | None) -> str:
    return "unknown" if value is None else describe_bytes(int(value))


# ---- names ---------------------------------------------------------------------------------------------------------


def archive_name(vmid: str, ctime: int) -> str:
    """The volume a restore reads on the abr storage, without the storage ID; it names the run file too."""
    return f"backup/{vmid}/qemu-{ctime}"


def run_base(vmid: str, ctime: int, storage: str = SHARED_STORAGE) -> str:
    """The name of a restore's run on its node, after the restore point: its files are <base>.json and .result.json in
    /run/abr. A server's own storage adds its name, so that the runs of two servers never meet."""
    return f"restore-{vmid}-{ctime}" if storage == SHARED_STORAGE else f"restore-{vmid}-{ctime}-{storage}"


def run_file_path(vmid: str, ctime: int, suffix: str = "json", storage: str = SHARED_STORAGE) -> str:
    return f"{RUN_FOLDER}/{run_base(vmid, ctime, storage)}.{suffix}"


def point_ctime(point: Mapping[str, Any]) -> int:
    """The restore point's time in seconds since 1970, as PVE names backups."""
    text = str(point.get("created_at") or "").strip().replace("Z", "+00:00")
    try:
        created = datetime.fromisoformat(text)
    except ValueError:
        return int(time.time())
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return int(created.timestamp())


# ---- chains --------------------------------------------------------------------------------------------------------


def disk_chain(
    points: list[dict[str, Any]],
    manifests: list[dict[str, Any]],
    drive: str,
    repository: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The backups of one disk to restore, oldest first: from its newest full backup up to the restore point.

    points and manifests run from the oldest point of the restore point's chain to the restore point itself. A point
    without the disk ends its chain, since a disk added again later starts with a full backup.
    """
    from ...services import session_manifests

    layers: list[dict[str, Any]] = []
    for point, manifest in zip(points, manifests):
        entry = next(
            (disk for disk in manifest.get("disks") or [] if isinstance(disk, dict) and disk.get("drive") == drive),
            None,
        )
        if entry is None:
            layers = []
            continue
        if not entry.get("abr_path") or not entry.get("abr_backup_name"):
            raise PveRestoreError(f"Restore point {point.get('id')} records no stored backup of disk {drive}")
        layer = {
            "point_id": str(point.get("id") or ""),
            "abr_path": session_manifests.relocated_disk_folder(manifest, point, str(entry["abr_path"]), repository),
            "abr_backup_name": str(entry["abr_backup_name"]),
            "store_mode": str(entry.get("store_mode") or ""),
            "logical_bytes": entry.get("logical_bytes"),
            "stored_bytes": entry.get("stored_bytes"),
            "index_digest": session_manifests.recorded_index_digest(manifest, entry),
        }
        layers = [layer] if starts_disk_chain(entry) else [*layers, layer]
    if not layers or not starts_disk_chain({"store_mode": layers[0]["store_mode"]}):
        raise PveRestoreError(f"The restore point's chain holds no full backup of disk {drive} to start from")
    return layers


def chain_bytes(chains: dict[str, list[dict[str, Any]]], capacities: dict[str, int], field: str) -> int:
    total = 0
    for drive, layers in chains.items():
        sizes = [layer.get(field) for layer in layers]
        known = bool(sizes) and all(isinstance(size, int) and not isinstance(size, bool) and size >= 0 for size in sizes)
        total += sum(sizes) if known else capacities.get(drive, 0)
    return total


def qualified_chains(chains: dict[str, list[dict[str, Any]]]) -> tuple[str, dict[str, list[str]]]:
    """One repository path for the run file, and each disk's chain as names below it."""
    paths = [layer["abr_path"] for layers in chains.values() for layer in layers]
    names = [layer["abr_backup_name"] for layers in chains.values() for layer in layers]
    common, qualified = chain_source_names(paths, names)
    result: dict[str, list[str]] = {}
    position = 0
    for drive, layers in chains.items():
        result[drive] = qualified[position : position + len(layers)]
        position += len(layers)
    return common, result


def chain_digests(chains: dict[str, list[dict[str, Any]]]) -> dict[str, list[str | None]]:
    """The digests of the indexes of each disk's chain for the run file, for the disks that have any recorded."""
    recorded = {drive: [layer.get("index_digest") or None for layer in layers] for drive, layers in chains.items()}
    return {drive: digests for drive, digests in recorded.items() if any(digests)}


# ---- the guest configuration ---------------------------------------------------------------------------------------


def map_lines(guest_config: str) -> dict[str, dict[str, str]]:
    """The disks the guest configuration restores, by config key: the device, storage and format PVE recorded."""
    disks = {}
    for line in guest_config.splitlines():
        match = _MAP_LINE.match(line)
        if match:
            key, device, storage, image_format = match.groups()
            disks[key] = {"device": device, "storage": storage, "format": image_format}
    return disks


def _net_value(value: str, bridge: str | None, link_down: bool) -> str:
    parts = [part for part in value.split(",") if part]
    keys = [part.partition("=")[0] for part in parts]
    for key, wanted in (("bridge", bridge), ("link_down", "1" if link_down else None)):
        if wanted is None:
            continue
        if key in keys:
            parts[keys.index(key)] = f"{key}={wanted}"
        else:
            parts.append(f"{key}={wanted}")
            keys.append(key)
    return ",".join(parts)


def restore_guest_config(
    guest_config: str,
    *,
    name: str | None = None,
    storages: Mapping[str, str] | None = None,
    bridges: Mapping[str, str] | None = None,
    link_down: bool = False,
    left_out: Collection[str] = (),
) -> str:
    """The guest configuration PVE restores the VM from: the backup's, with the VM's name, the storage of each disk
    and the bridge of each network adapter changed, and the adapters' links down when asked. A disk left out loses its
    map line, so PVE keeps its config line as it is and restores nothing to it."""
    storages = storages or {}
    bridges = bridges or {}
    lines = []
    named = False
    in_main = True
    for line in guest_config.splitlines():
        in_main = in_main and not line.startswith("[")
        disk = _MAP_LINE.match(line)
        net = _NET_LINE.match(line) if in_main else None
        if disk and disk.group(1) in left_out:
            continue
        if disk and disk.group(1) in storages:
            key, device, _storage, image_format = disk.groups()
            line = f"#qmdump#map:{key}:{device}:{storages[key]}:{image_format}:"
        elif in_main and name is not None and _NAME_LINE.match(line):
            line = f"name: {name}"
            named = True
        elif net and (net.group(1) in bridges or link_down):
            line = f"{net.group(1)}: {_net_value(net.group(2), bridges.get(net.group(1)), link_down)}"
        lines.append(line)
    if name is not None and not named:
        lines.insert(0, f"name: {name}")
    return "\n".join(lines) + "\n"


def is_passthrough(disk: Mapping[str, Any]) -> bool:
    """A physical disk the VM uses by its path, which no storage holds."""
    return str(disk.get("datastore_path") or "").startswith("/")


def backup_adapters(vm_config: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The network adapters the backup recorded, in the order the restore wizard numbers them."""
    adapters = vm_config.get("network_adapters")
    if isinstance(adapters, list) and adapters:
        return [dict(adapter) for adapter in adapters if isinstance(adapter, dict)]
    config = vm_config.get("config") if isinstance(vm_config.get("config"), dict) else {}
    return [
        {"label": adapter["name"], "network": adapter["network"], "connected": adapter["connected"]}
        for adapter in vm_network_adapters(str(vm_config.get("vmid") or ""), config)
    ]


def adapter_targets(vm_config: Mapping[str, Any], parameters: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each network adapter of the backup with the bridge it lands on: as mapped by its position or its bridge, and
    its own bridge otherwise."""
    by_index = {
        int(entry["index"]): str(entry.get("target_network") or "")
        for entry in parameters.get("network_adapter_map") or []
        if isinstance(entry, dict) and isinstance(entry.get("index"), int)
    }
    by_name = parameters.get("network_map") if isinstance(parameters.get("network_map"), dict) else {}
    planned = []
    for index, adapter in enumerate(backup_adapters(vm_config)):
        source = str(adapter.get("network") or "")
        planned.append(
            {
                "label": str(adapter.get("label") or f"net{index}"),
                "source_network": source,
                "target_network": by_index.get(index) or str(by_name.get(source) or "") or source,
            }
        )
    return planned


def disk_targets(
    disks: list[dict[str, Any]], parameters: Mapping[str, Any], current: Mapping[str, Any] | None
) -> dict[str, str]:
    """The storage each disk is restored to, by config key.

    In place, a disk goes where the VM keeps it now, or where it was backed up when the VM no longer has it. A new
    VM's disk goes where the restore maps it: by its position, by the storage it was backed up from, or to the
    restore's storage.
    """
    if current is not None:
        return {
            disk["drive"]: volume_storage(
                parse_property_string(str(current.get(disk["drive"]) or ""), "file").get("file", "")
            )
            or str(disk.get("storage") or "")
            for disk in disks
        }
    by_index = {
        int(entry["index"]): str(entry.get("target_datastore") or "")
        for entry in parameters.get("disk_datastore_map") or []
        if isinstance(entry, dict) and isinstance(entry.get("index"), int)
    }
    by_storage = parameters.get("datastore_map") if isinstance(parameters.get("datastore_map"), dict) else {}
    default = str(parameters.get("target_datastore_name") or "")
    return {
        disk["drive"]: by_index.get(position)
        or str(by_storage.get(str(disk.get("storage") or "")) or "")
        or default
        or str(disk.get("storage") or "")
        for position, disk in enumerate(disks, start=1)
    }


# ---- the run file --------------------------------------------------------------------------------------------------


def restore_repository(repository: dict[str, Any]) -> dict[str, Any]:
    """The repository of a restore's run file: on S3, with the threads and read-ahead nbdkit-abr-plugin reads with."""
    s3 = repository.get("s3")
    if repository.get("mode") != "s3" or not isinstance(s3, dict):
        return repository
    threads, ahead = s3_chain_read_settings()
    return {**repository, "s3": {**s3, "read_threads": threads, "read_ahead": ahead}}


def build_run_file(
    *,
    run_id: str,
    task_user: str,
    storage: str,
    archive: str,
    target_vmid: str,
    guest_config: str,
    firewall_config: str | None,
    repository: dict[str, Any],
    secrets: dict[str, str],
    disks: list[dict[str, Any]],
    chains: dict[str, list[str]],
    digests: dict[str, list[str | None]] | None = None,
    now: datetime,
) -> dict[str, Any]:
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    return {
        "format": "abr-pve-run",
        "version": 1,
        "kind": "restore",
        "run_id": run_id,
        "created": now.strftime(stamp),
        "expires": (now + timedelta(minutes=env_int("ALTASTOR_PVE_RUN_FILE_MINUTES"))).strftime(stamp),
        "task_user": task_user,
        "storage": storage,
        "archive": archive,
        "target_vmid": int(target_vmid),
        "guest_config": guest_config,
        "firewall_config": firewall_config or None,
        "repository": restore_repository(repository),
        "disks": {
            drive_device(disk["drive"]): {
                "size": int(disk["capacity_bytes"]),
                "chain": chains[disk["drive"]],
                **({"index_digests": digests[disk["drive"]]} if disk["drive"] in (digests or {}) else {}),
            }
            for disk in disks
        },
        "secrets": {key: value for key, value in secrets.items() if value},
    }


# ---- one restore of an archive at a time ---------------------------------------------------------------------------

_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}


def _archive_lock(hypervisor_id: str, node: str, archive: str) -> threading.Lock:
    """Two restores of one restore point on one node would share a run file."""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(f"{hypervisor_id}/{node}/{archive}", threading.Lock())


def _acquire(lock: threading.Lock, stopped: Callable[[], bool], waiting: Callable[[], None]) -> bool:
    told = False
    while not lock.acquire(timeout=5.0):
        if stopped():
            return False
        if not told:
            waiting()
            told = True
    return True


# ---- following the task --------------------------------------------------------------------------------------------

_IMPORTING = re.compile(r"^importing drive '(drive-[a-z]+[0-9]+(?:-backup)?)' from '(\S+)'$")
_SERVING = re.compile(r"^INFO: serving (drive-\S+) from a chain of ([0-9]+) backups? at (\S+)$")
_TRANSFERRED = re.compile(r"^transferred .* \(([0-9]+(?:\.[0-9]+)?)%\)$")
NBDKIT_LOG_DIR = "/var/log/abr"
_COPY_ERROR = re.compile(r"^qemu-img: error while (reading|writing)\b.*?: (.+)$")


class CopyError(NamedTuple):
    drive: str
    reading: bool
    reason: str


class RestoreLog:
    """Turns the restore task's log into progress and messages: the provider serving each disk, and qemu-img's
    percentages while PVE copies it. Each disk counts by its size.

    With stall_seconds it also tells when the copy of a disk has stood still for too long: see stalled."""

    def __init__(
        self,
        sizes: dict[str, int],
        emit: Callable[..., None],
        start: int = 20,
        span: int = 70,
        *,
        copying: str = "",
        stall_seconds: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sizes = {device: max(size, 1) for device, size in sizes.items()}
        self.percent: dict[str, float] = {}
        self.current = copying
        self.stall_seconds = stall_seconds
        self.clock = clock
        self.moved_at = clock()
        self.reported = -10
        self.emit = emit
        self.start = start
        self.span = span
        self.lines = 0
        self.errors: list[str] = []
        self.copy_error: CopyError | None = None

    def progress(self) -> int:
        total = sum(self.sizes.values()) or 1
        done = sum(self.sizes[device] * self.percent.get(device, 0) / 100 for device in self.sizes)
        return self.start + int(self.span * done / total)

    def stalled(self) -> str:
        """What to say of a copy that has made no progress for too long, or an empty text.

        After the last percent the node may still send much of the disk from its memory to the storage, without a word,
        so that end gets longer. So does a copy taken up again after a restart, which may be there already.
        """
        if not self.current or not self.stall_seconds:
            return ""
        percent = self.percent.get(self.current)
        timeout = flush_timeout_seconds if percent is None or percent >= 100 else progress_timeout_seconds
        idle = self.clock() - self.moved_at
        if idle < timeout(self.stall_seconds, self.sizes.get(self.current, 0)):
            return ""
        done = "" if percent is None else f" with {int(percent)}% of it done"
        return f"PVE made no progress copying {self.current} for {int(idle)} s{done}"

    def line(self, text: str) -> None:
        self.lines += 1
        text = text.rstrip()
        transferred = _TRANSFERRED.match(text)
        if transferred and self.current:
            percent = min(float(transferred.group(1)), 100.0)
            if percent != self.percent.get(self.current):
                self.moved_at = self.clock()
            self.percent[self.current] = percent
            if percent >= self.reported + 10 or percent >= 100:
                self.reported = int(percent // 10 * 10)
                self.emit("transfer", self.progress(), f"{self.current}: {int(percent)}%", log_entry=False)
            return
        serving = _SERVING.match(text)
        importing = _IMPORTING.match(text)
        copy_error = _COPY_ERROR.match(text)
        if copy_error:
            if self.copy_error is None:
                self.copy_error = CopyError(self.current, copy_error.group(1) == "reading", copy_error.group(2))
        elif serving:
            count = int(serving.group(2))
            backups = f"{count} backup{'' if count == 1 else 's'}"
            self.emit(
                "transfer", self.progress(), f"{serving.group(1)}: serving a chain of {backups} at {serving.group(3)}"
            )
        elif importing:
            if self.current:
                self.percent[self.current] = 100
            self.current = importing.group(1)
            self.moved_at = self.clock()
            self.reported = -10
            size = self.sizes.get(self.current)
            self.emit(
                "transfer",
                self.progress(),
                f"{self.current}: PVE copies it to its new volume" + (f" ({_gib(size)})" if size else ""),
            )
        elif text.startswith(("ERROR:", "TASK ERROR:", "error ", "unable to restore")):
            message = text.split(":", 1)[1].strip() if text.startswith(("ERROR:", "TASK ERROR:")) else text
            self.errors.append(message)
            self.emit("transfer", self.progress(), text, log_level="error")
        elif text.startswith(("WARN:", "warning:")):
            self.emit("transfer", self.progress(), text, log_level="warn")


# ---- the session ---------------------------------------------------------------------------------------------------


def _hypervisor(task: dict[str, Any]) -> dict[str, Any]:
    hypervisor = HYPERVISORS.get(str(task.get("hypervisor_id") or ""))
    if not hypervisor:
        raise PveRestoreError(f"Hypervisor not found: {task.get('hypervisor_id')}")
    if hypervisor.get("kind") != HYPERVISOR_KIND:
        raise PveRestoreError(f"A Proxmox VE restore needs a Proxmox VE inventory, got {hypervisor.get('kind')!r}")
    return hypervisor


def _load_manifest(point: dict[str, Any], manifest_path: str = "", repository_id: str = "") -> dict[str, Any]:
    """A restore point's manifest, as the repository it is restored from holds it."""
    from ...services import session_manifests

    placement = {"repository_id": repository_id or point.get("repository_id"), "manifest_path": manifest_path}
    try:
        manifest = session_manifests.restore_manifest(point, placement=placement)
    except session_manifests.ManifestUnreadable as exc:
        repository = REPOSITORIES.get(str(placement["repository_id"] or ""))
        refusal = s3_refusal(repository, str(exc))
        if refusal is not None:
            logger.warning("The manifest of restore point %s cannot be read: %s", point.get("id"), exc)
            raise PveRestoreError(
                f"The manifest of restore point {point.get('id')} cannot be read from repository "
                f"{repository_name(repository)}: {refusal}"
            ) from exc
        raise PveRestoreError(
            f"The manifest of restore point {point.get('id')} cannot be read: {without_create_hint(str(exc))}"
        ) from exc
    except session_manifests.ManifestNotFound as exc:
        raise PveRestoreError(f"The manifest of restore point {point.get('id')} cannot be read: {exc}") from exc
    if str(manifest.get("hypervisor_kind") or "") != HYPERVISOR_KIND:
        raise PveRestoreError(f"Restore point {point.get('id')} was not written by a Proxmox VE backup")
    return manifest


def _record_run(progress_callback: ProgressCallback, run: dict[str, Any]) -> None:
    if progress_callback is None:
        return
    try:
        progress_callback({"updated_at": utc_now(), "log_entry": False, "pve_run": dict(run)})
    except TaskStopRequested:
        pass


def _remove_run_files(shell: NodeShell, vmid: str, ctime: int, storage: str = SHARED_STORAGE) -> None:
    try:
        shell.helper.remove_run(run_base(vmid, ctime, storage))
    except (SshError, OSError) as exc:
        logger.warning(
            "Could not remove the run files of %s on %s: %s", run_base(vmid, ctime, storage), shell.address, exc
        )


def _read_result(
    shell: NodeShell, vmid: str, ctime: int, run_id: str, storage: str = SHARED_STORAGE
) -> dict[str, Any] | None:
    try:
        data = shell.helper.get_result(f"{run_base(vmid, ctime, storage)}.result.json")
    except (SshError, OSError) as exc:
        logger.warning("Could not read the result file of the restore on %s: %s", shell.address, exc)
        return None
    if not data:
        return None
    try:
        result = json.loads(data)
    except ValueError:
        return None
    return result if isinstance(result, dict) and str(result.get("run_id") or "") == run_id else None


def _serving_devices(result: Mapping[str, Any] | None) -> list[str]:
    """The NBD devices of the disks the provider had not released yet, by the result file."""
    disks = (result or {}).get("disks")
    if not isinstance(disks, dict):
        return []
    return sorted(
        {
            str(disk["nbd_device"])
            for disk in disks.values()
            if isinstance(disk, dict) and disk.get("status") == "serving" and disk.get("nbd_device")
        }
    )


def _devices_left(node: str, devices: list[str], why: str) -> str:
    commands = "; ".join(f"nbd-client -d {device}" for device in devices)
    return (
        f"NBD device(s) {', '.join(devices)} on node {node} are still attached ({why}); detach them as root on the node "
        f"with {commands}"
    )


def clean_restore(
    shell: NodeShell, node: str, base: str, result: dict[str, Any] | None, emit: Callable[..., None]
) -> str:
    """Has the node helper release what a restore's task left behind when it ended without the provider's cleanup, as
    when it was killed: the NBD devices it read from, with their nbdkit, and the lock "create" of its VM, which the
    inventory's token may not skip. Returns what is still left on the node, or an empty text."""
    try:
        answer = shell.helper.clean_restore(base)
    except (SshError, OSError) as exc:
        logger.warning("Could not release what restore %s left on %s: %s", base, shell.address, exc)
        devices = _serving_devices(result)
        return _devices_left(node, devices, f"the node helper did not release them: {exc}") if devices else ""
    devices = answer.get("devices") if isinstance(answer.get("devices"), dict) else {}
    released = [str(device) for device in devices.get("released") or []]
    kept = devices.get("kept") if isinstance(devices.get("kept"), dict) else {}
    vm = answer.get("vm") if isinstance(answer.get("vm"), dict) else {}
    if released:
        emit(
            "finalize",
            90,
            f"The restore task had left NBD device(s) {', '.join(released)} attached on node {node}; released them",
        )
    if vm.get("unlocked"):
        emit("finalize", 90, f"The restore task had left VM {vm.get('vmid')} locked ({vm.get('lock')}); unlocked it")
    left = []
    if kept:
        reasons = "; ".join(f"{device}: {reason}" for device, reason in sorted(kept.items()))
        left.append(_devices_left(node, sorted(str(device) for device in kept), reasons))
    if vm.get("kept"):
        left.append(f"VM {vm.get('vmid')} on node {node} stays locked ({vm.get('lock')}): {vm['kept']}")
    return "; ".join(left)


def _failure(status: dict[str, Any], result: dict[str, Any] | None, errors: list[str]) -> str:
    """Why a restore failed: the task's own error, which carries the provider's reason, and an error line of the task
    log that tells more. PVE's note that it left the VM behind is not one: abr-core removes that VM."""
    reason = task_error(status) or str((result or {}).get("error") or "").strip() or "unknown error"
    more = [line for line in errors if line not in reason and reason not in line and "NOT cleaned up" not in line]
    return reason.rstrip(".") + (f"; the task log says: {more[0].rstrip('.')}" if more else "")


_COPY_FAILED = re.compile(r"copy failed|qemu-img|input/output error|\bnbd\b", re.IGNORECASE)


def copy_failed(reason: str, errors: Collection[str]) -> bool:
    return any(_COPY_FAILED.search(str(text or "")) for text in (reason, *errors))


def damaged_layer(
    repository: Mapping[str, Any],
    chains: Mapping[str, list[dict[str, Any]]],
    encryption_key: str,
    emit: Callable[..., None],
) -> tuple[str | None, bool]:
    emit("finalize", 90, "PVE could not copy the backup data; checking that data on this backup server")
    whole = True
    for drive, layers in chains.items():
        for layer in layers:
            try:
                verify_disk_tool_backup(
                    dict(repository), layer["abr_path"], layer["abr_backup_name"], encryption_key=encryption_key
                )
            except DiskToolCorruptBackup as exc:
                chain_id = str((BACKUPS.get(layer["point_id"]) or {}).get("chain_id") or "")
                check = condense_disk_tool_message(exc)
                if exc.unread_object:
                    return (
                        f"the backup data cannot be read: backup {layer['abr_backup_name']} of disk {drive}, in restore point "
                        f"{layer['point_id']}: {check}"
                        + (f". Run abr backup verify --id {chain_id} to mark the damaged restore points" if chain_id else "")
                    ), False
                return (
                    f"the backup data is damaged: backup {layer['abr_backup_name']} of disk {drive}, in restore point "
                    f"{layer['point_id']}, fails its CRC32C check ({exc.corrupt_ranges} of {exc.data_ranges} data ranges"
                    + (f"; {check}" if check else "")
                    + ")"
                    + (f". Run abr backup verify --id {chain_id} to mark the damaged restore points" if chain_id else "")
                ), False
            except DiskToolUnreadData as exc:
                return (
                    f"the backup data cannot be read: backup {layer['abr_backup_name']} of disk {drive}, in restore point "
                    f"{layer['point_id']}: {exc}"
                ), False
            except StorageToolError as exc:
                whole = False
                logger.warning("Could not check backup %s of disk %s: %s", layer["abr_backup_name"], drive, exc)
    return None, whole


def _repository_place(run_repository: Mapping[str, Any]) -> tuple[str, list[str]]:
    if run_repository.get("mode") == "s3":
        s3 = run_repository.get("s3") or {}
        bucket = str(run_repository.get("folder") or "")
        endpoint = str(s3.get("endpoint") or "")
        if endpoint:
            return f"S3 bucket {bucket} at endpoint {endpoint}", [bucket, endpoint]
        region = str(s3.get("region") or "")
        return f"S3 bucket {bucket}" + (f" in region {region}" if region else ""), [bucket, region]
    share = str((run_repository.get("smb") or {}).get("share") or "")
    return f"share {share}", [share]


_NODE_CHECK_ERRORS = (PveBackupError, SshError, OSError, ValueError, KeyError)


def _names(reason: str, part: str) -> bool:
    return bool(part) and re.search(rf"(?<![\w./-]){re.escape(part)}(?![\w/-]|\.\w)", reason) is not None


def stalled_advice(node: str, repository_label: str, storages: Mapping[str, str], device: str) -> str:
    target = storages.get(device.removeprefix("drive-").removesuffix("-backup"))
    return (
        f"Check repository {repository_label}, the network between it and {node}, and the storage the disk goes to"
        + (f" ({target})" if target else "")
        + ". If they are only slow, raise BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS"
    )


def lost_repository(
    shell: NodeShell,
    node: str,
    repository: Mapping[str, Any],
    common_path: str,
    node_address: str,
    emit: Callable[..., None],
) -> tuple[str | None, bool]:
    name = repository_name(dict(repository))
    try:
        run_repository, secrets = node_repository(dict(repository), common_path, node_address)
        checking = f"PVE could not copy the backup data; checking that node {node} still reaches repository {name}"
        emit("finalize", 90, checking)
        needed = {key: value for key, value in secrets.items() if key in ("secret_key", "smb_password")}
        reason = shell.helper.check_repository(run_repository, needed)
        if not reason:
            return None, True
        refusal = s3_refusal(dict(repository), reason)
        cause = None if refusal else repository_access_cause(dict(repository), Path(common_path), writes=False)
    except _NODE_CHECK_ERRORS as exc:
        logger.warning("Could not ask node %s whether it reaches repository %s: %s", node, name, exc)
        return None, False
    if refusal:
        return f"node {node} cannot use repository {name}: {refusal.rstrip('. ')}", False
    reason = without_create_hint(reason).rstrip(". ")
    place, parts = _repository_place(run_repository)
    where = "" if all(_names(reason, part) for part in parts) else f" ({place})"
    if cause:
        return f"node {node} cannot reach repository {name}{where}: {reason}. The cause: {cause}", False
    return f"node {node} lost repository {name}{where} during the copy: {reason}", False


def interrupted_copy(
    error: CopyError, node: str, vmid: str, repository: str, storages: Mapping[str, str], *, reachable: bool
) -> str:
    drive = error.drive.removeprefix("drive-").removesuffix("-backup")
    disk = f"disk {drive}" if drive else "a disk"
    if not error.reading:
        target = f"storage {storages[drive]}" if storages.get(drive) else "its new volume"
        return f"node {node} could not write {disk} to {target} ({error.reason})"
    again = " but reaches it again now, so it may have lost it for a while" if reachable else ""
    return (
        f"node {node} could not read {disk} from repository {repository} during the copy ({error.reason}){again}. See "
        f"the log nbdkit wrote then, {NBDKIT_LOG_DIR}/nbdkit-{vmid}-{error.drive or '*'}-*.log on that node, for the reason"
    )


def _vm_path(node: str, vmid: str) -> str:
    return f"/nodes/{quote(node, safe='')}/qemu/{quote(str(vmid), safe='')}"


def _run_task(cluster: PveNode, path: str, method: str = "POST", **params: Any) -> dict[str, Any]:
    upid = cluster.api.start_task(path, method=method, **params)
    return cluster.api.wait_task(upid)


def replication_ends(cluster: PveNode, vmid: str, vm_name: str) -> str:
    try:
        jobs = cluster.api.get("/cluster/replication") or []
    except PveApiError as exc:
        logger.warning("Could not ask Proxmox VE for the replication jobs of VM %s: %s", vmid, exc)
        return ""
    own = [job for job in jobs if isinstance(job, dict) and str(job.get("guest") or str(job.get("id")).split("-")[0]) == str(vmid)]
    if not own:
        return ""
    named = ", ".join(f"{job.get('id')} to node {job.get('target')}" for job in own)
    return (
        f"Proxmox VE replicates {vm_name} ({vmid}): replication job {named}. This restore writes new disks, which the "
        "replication cannot go on from. After the restore delete the job and create it again; until then the other node "
        "keeps the copy from before the restore"
    )


def _stop_vm(cluster: PveNode, node: str, vmid: str, vm_name: str, emit: Callable[..., None]) -> None:
    """Turns the VM off, as PVE restores only over a VM that does not run."""
    if cluster.vm_state(node, vmid) != "running":
        return
    emit("prepare", 14, f"Turning off {vm_name} ({vmid}) on node {node} for the in-place restore")
    status = _run_task(cluster, f"{_vm_path(node, vmid)}/status/stop")
    if not task_succeeded(status):
        raise PveRestoreError(f"{vm_name} ({vmid}) could not be turned off: {task_error(status)}")
    # An HA-managed VM stops after its task has ended.
    deadline = time.monotonic() + STATE_WAIT_SECONDS
    while cluster.vm_state(node, vmid) == "running":
        if time.monotonic() > deadline:
            raise PveRestoreError(f"{vm_name} ({vmid}) still runs {int(STATE_WAIT_SECONDS)}s after it was turned off")
        time.sleep(2)


def _destroy_vm(cluster: PveNode, node: str, vmid: str) -> str:
    """Removes the VM a failed restore created; returns what is left to do by hand, or an empty text."""
    try:
        status = _run_task(cluster, _vm_path(node, vmid), "DELETE", purge=1, **{"destroy-unreferenced-disks": 1})
    except PveApiError as exc:
        return what_is_left(cluster, node, vmid, str(exc))
    if not task_succeeded(status):
        return what_is_left(cluster, node, vmid, task_error(status))
    return ""


def what_is_left(cluster: PveNode, node: str, vmid: str, why: str) -> str:
    by_hand = f"VM {vmid} the restore created on node {node} could not be removed ({why}); remove it by hand"
    try:
        present = any(
            str(item.get("vmid")) == str(vmid) for item in cluster.api.get(f"/nodes/{quote(node, safe='')}/qemu") or []
        )
        if present:
            return by_hand
        volumes = sorted(
            str(item.get("volid"))
            for storage in cluster.image_storages(node)
            for item in cluster.api.get(
                f"/nodes/{quote(node, safe='')}/storage/{quote(storage, safe='')}/content", content="images", vmid=vmid
            )
            or []
            if item.get("volid") and item.get("content") == "images" and str(item.get("vmid") or "") == str(vmid)
        )
    except PveApiError:
        return by_hand
    if volumes:
        return (
            f"VM {vmid} the restore created on node {node} is gone, but its volumes {', '.join(volumes)} are left; "
            "remove them by hand with pvesm free <volume>"
        )
    return f"PVE had already removed VM {vmid} the restore created on node {node}; nothing of it is left"


CONFIG_GROUPS = (
    (
        "options",
        "VM.Config.Options",
        frozenset(
            {
                "agent", "autostart", "bios", "description", "keyboard", "localtime", "migrate_downtime",
                "migrate_speed", "name", "onboot", "ostype", "protection", "reboot", "startdate", "tags", "tdf",
                "template",
            }
        ),
        None,
    ),
    ("network", "VM.Config.Network", frozenset(), re.compile(r"net\d+")),
    (
        "CPU",
        "VM.Config.CPU",
        frozenset({"cores", "cpu", "cpulimit", "cpuunits", "numa", "smp", "sockets", "vcpus"}),
        re.compile(r"numa\d+"),
    ),
    ("memory", "VM.Config.Memory", frozenset({"memory", "balloon", "shares", "allow-ksm"}), None),
    (
        "hardware",
        "VM.Config.HWType",
        frozenset(
            {"acpi", "hotplug", "kvm", "machine", "scsihw", "smbios1", "tablet", "vga", "watchdog", "audio0", "rng0"}
        ),
        None,
    ),
)
_DRIVE_KEY = re.compile(r"(?:ide|sata|scsi|virtio|unused)\d+|efidisk0|tpmstate0|boot|bootdisk")
_NOT_CONFIG = frozenset({"digest", "meta", "lock", "pending", "runningcpu", "runningmachine", "vmgenid", "parent"})
_CLOUD_INIT = re.compile(r"ci[a-z]*|ipconfig\d+|sshkeys|nameserver|searchdomain")
_SHELL_KEYS = frozenset({"memory", "meta", "digest", "vmgenid"})


def saved_config(config: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in config.items()
        if key not in _NOT_CONFIG and not _DRIVE_KEY.fullmatch(key) and isinstance(value, (str, int, float))
    }


def failed_restore_shell(config: dict[str, Any], backup_uuid: str) -> bool:
    if config.get("name") or vm_disks("", config):
        return False
    return set(config) <= _SHELL_KEYS or bool(backup_uuid and smbios_uuid(config.get("smbios1")) == backup_uuid)


def _group_of(key: str) -> int | None:
    for index, (_label, _privilege, keys, pattern) in enumerate(CONFIG_GROUPS):
        if key in keys or (pattern is not None and pattern.fullmatch(key)):
            return index
    return None


def _setting(key: str, value: Any) -> str:
    return key if key == "cipassword" else f'{key}="{value}"'


def _put(cluster: PveNode, node: str, vmid: str, values: dict[str, Any]) -> str | None:
    try:
        cluster.api.put(f"{_vm_path(node, vmid)}/config", **values)
    except PveApiError as exc:
        return str(exc).split("/config: ", 1)[-1].strip()
    return None


def put_back_config(
    cluster: PveNode, node: str, vmid: str, original: dict[str, Any]
) -> tuple[list[str], list[str], bool]:
    groups: dict[int, dict[str, Any]] = {}
    by_hand: list[str] = []
    for key, value in saved_config(original).items():
        index = _group_of(key)
        if key in ("name", "tags"):
            continue
        if index is not None:
            groups.setdefault(index, {})[key] = value
        elif _CLOUD_INIT.fullmatch(key):
            by_hand.append(f"{_setting(key, value)} (needs VM.Config.Cloudinit)")
        else:
            by_hand.append(f"{_setting(key, value)} (only root may set it)")
    put_back: list[str] = []
    name_back = True
    if original.get("name"):
        refused = _put(cluster, node, vmid, {"name": original["name"]})
        name_back = refused is None
        if refused:
            by_hand.append(f'{_setting("name", original["name"])} ({refused})')
    for index in sorted(groups):
        label, _privilege, _keys, _pattern = CONFIG_GROUPS[index]
        values = groups[index]
        if _put(cluster, node, vmid, values) is None:
            put_back.append(label)
            continue
        taken = False
        for key, value in values.items():
            refused = _put(cluster, node, vmid, {key: value})
            if refused:
                by_hand.append(f"{_setting(key, value)} ({refused})")
            else:
                taken = True
        if taken:
            put_back.append(f"part of its {label}")
    if original.get("tags"):
        refused = _put(cluster, node, vmid, {"tags": original["tags"]})
        if refused:
            by_hand.append(f"{_setting('tags', original['tags'])} ({refused})")
    return put_back, by_hand, name_back


def earlier_saved_config(hypervisor_id: str, vmid: str) -> dict[str, Any] | None:
    found: tuple[str, dict[str, Any]] | None = None
    query = {"task_type": "restore", "hypervisor_id": hypervisor_id, "result.pve_run.original_config": {"$type": "object"}}
    for record in task_history.candidates_or_known(query, PVE_RUN_FIELDS):
        result = record.get("result") if isinstance(record.get("result"), dict) else {}
        run = result.get("pve_run") if isinstance(result.get("pve_run"), dict) else {}
        saved = run.get("original_config")
        if (
            record.get("task_type") == "restore"
            and str(record.get("hypervisor_id") or "") == hypervisor_id
            and str(run.get("target_vmid") or "") == vmid
            and isinstance(saved, dict)
            and saved.get("name")
        ):
            created = str(record.get("created_at") or "")
            if found is None or created > found[0]:
                found = (created, saved)
    return dict(found[1]) if found else None


def _listed(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _in_place_failed(
    cluster: PveNode, node: str, vmid: str, vm_name: str, original: dict[str, Any] | None
) -> str:
    try:
        current = cluster.vm_config(node, vmid)
    except PveApiError:
        return (
            f". Check {vm_name} ({vmid}): PVE may have removed its drives and replaced its configuration before the "
            "restore failed"
        )
    left = vm_disks(vmid, current)
    if left and current.get("name"):
        return f". {vm_name} ({vmid}) keeps its {len(left)} disk(s) and its configuration"
    if current.get("name"):
        return _in_place_note(cluster, node, vmid, vm_name)
    replaced = f"PVE had removed the drives of VM {vmid}, formerly {vm_name}, and replaced its configuration"
    if current.get("lock"):
        return (
            f". {replaced} before the restore failed, and left it locked ({current['lock']}): run qm unlock {vmid} "
            "on the node, then restore it again"
        )
    if not original:
        return f". {replaced} before the restore failed; restore it again"
    put_back, by_hand, name_back = put_back_config(cluster, node, vmid, original)
    remedy = (
        f"; restore it again, or set by hand what was not put back: {'; '.join(by_hand)}. Where the inventory's "
        "token lacks a privilege, abr inventory edit --password gives it"
        if by_hand
        else "; restore it again"
    )
    if not put_back and not name_back:
        return f". {replaced} before the restore failed; none of its settings could be put back{remedy}"
    named = f"{vm_name} ({vmid})" if name_back else f"VM {vmid}, formerly {vm_name},"
    back = ["name", *put_back] if name_back and original.get("name") else put_back
    return (
        f". PVE had removed the drives of {named} and replaced its configuration before the restore failed; its "
        f"{_listed(back) if back else 'no'} settings were put back, not its drives and boot order{remedy}"
    )


def _in_place_note(cluster: PveNode, node: str, vmid: str, vm_name: str) -> str:
    """What a failed restore left of the VM it replaced: PVE removes its disks before it writes the restored ones."""
    try:
        left = vm_disks(vmid, cluster.vm_config(node, vmid))
    except PveApiError:
        return f". Check {vm_name} ({vmid}): PVE may have removed its disks before the restore failed"
    if left:
        return f". {vm_name} ({vmid}) keeps its {len(left)} disk(s)"
    return f". PVE had removed the disks of {vm_name} ({vmid}) before the restore failed; restore it again"


def _check_storages(cluster: PveNode, node: str, storages: dict[str, str]) -> None:
    available = cluster.image_storages(node)
    for drive, storage in sorted(storages.items()):
        info = available.get(storage)
        if info is None:
            raise PveRestoreError(
                f"Storage {storage} for disk {drive} does not hold VM disks on node {node}, or is not enabled there"
            )
        if not info.get("active"):
            raise PveRestoreError(f"Storage {storage} for disk {drive} is not active on node {node}")


def _check_room(
    cluster: PveNode,
    node: str,
    storages: Mapping[str, str],
    disk_room: Mapping[str, Mapping[str, Any]],
    vm_id: str | None,
) -> None:
    if not disk_room:
        return
    try:
        room, _ = cluster.room_for(node, vm_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("The free space of the storages on node %s could not be read again before the restore: %s", node, exc)
        return
    shortfalls = room_shortfalls(storages, disk_room, room, in_place=vm_id is not None)
    if shortfalls:
        raise PveRestoreError(f"{shortfall_text(shortfalls[0], node)}. The restore stopped before it changed any VM")


def nbd_devices(shell: NodeShell) -> tuple[int, int]:
    """The kernel NBD devices of a node and how many are in use; 0 devices when the nbd module is not loaded."""
    return shell.helper.nbd_devices()


def _check_nbd_devices(shell: NodeShell, node: str) -> None:
    """A restore holds one kernel NBD device while PVE copies a disk, so it needs one free on its node."""
    total, used = nbd_devices(shell)
    if total == 0:
        raise PveRestoreError(
            f"The nbd kernel module is not loaded on node {node}; restores need it. The abr-pve-backup package loads "
            "it at boot and when it is installed"
        )
    if used >= total:
        raise PveRestoreError(
            f"All {total} kernel NBD devices of node {node} are in use, by other restores or other NBD users; each "
            "restore needs one while PVE copies a disk. Run the restore when one has ended"
        )


def _check_bridges(cluster: PveNode, node: str, adapters: list[dict[str, Any]], *, in_place: bool = False) -> None:
    bridges = set(cluster.bridges(node))
    known = ", ".join(sorted(bridges)) or "its bridges"
    for adapter in adapters:
        bridge = adapter["target_network"]
        if not bridge or bridge in bridges:
            continue
        other = (
            f"restore the VM as a new VM and map the adapter to one of {known}"
            if in_place
            else f"map it to one of {known}"
        )
        refused = cluster.bridge_use_refused(bridge)
        if refused is not None:
            user, path = refused
            raise PveRestoreError(
                f"Network adapter {adapter['label']} would land on bridge {bridge}, which AltaStor may not use: its "
                f"Proxmox VE user {user} has no SDN.Use on {path}, so node {node} does not list the bridge to it "
                f"either. Give {user} SDN.Use on {path} in Proxmox VE, or {other}"
            )
        fix = f"add the bridge to the node, or {other}" if in_place else other
        raise PveRestoreError(
            f"Network adapter {adapter['label']} would land on bridge {bridge}, which node {node} does not have; {fix}"
        )


def _find_unrecorded(
    cluster: PveNode, earlier_run: dict[str, Any], task_id: str, emit: Callable[..., None]
) -> dict[str, Any] | None:
    """The restore task a session started before the server stopped, to follow again, or None when it never started."""
    node = str(earlier_run.get("node") or "")
    target_vmid = str(earlier_run.get("target_vmid") or "")
    upid = find_started_task(
        cluster.api,
        node,
        vmid=target_vmid,
        task_type="qmrestore",
        user=cluster.access.token_id,
        run_id=str(earlier_run.get("run_id") or task_id),
        since=float(earlier_run.get("prepared_at") or 0),
        # A VMID the session chose for a new VM is its own, even when the provider refused the run before it logged it.
        any_of_vm=bool(earlier_run.get("created_vm")),
    )
    if upid is None:
        emit("prepare", 8, f"The restore this session prepared on node {node} before the server stopped never started")
        return None
    emit(
        "prepare", 8, f"Found restore task {upid} on node {node}, which this session started before the server stopped"
    )
    return {**earlier_run, "upid": upid, "started_at": utc_now()}


def run_pve_restore(task: dict[str, Any], progress_callback: ProgressCallback = None) -> dict[str, Any]:
    start_time = time.time()
    task_id = str(task.get("id") or "")
    hypervisor = _hypervisor(task)
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    existing = task.get("result") if isinstance(task.get("result"), dict) else {}
    earlier_run = existing.get("pve_run") if isinstance(existing.get("pve_run"), dict) else {}
    resumed = earlier_run if earlier_run.get("upid") else None
    # The server stopped after the session prepared its restore and before it recorded the task's UPID.
    unrecorded = resumed is None and earlier_run.get("state") == STARTING

    point_id = str(parameters.get("point_id") or "")
    point = BACKUPS.get(point_id) if point_id else None
    if not isinstance(point, dict):
        raise PveRestoreError(f"Restore point {point_id} is no longer in the catalog")
    manifest = _load_manifest(point, str(parameters.get("manifest_path") or ""), str(parameters.get("repository_id") or ""))
    vm_config = manifest.get("vm_config") if isinstance(manifest.get("vm_config"), dict) else {}
    guest_config = str(vm_config.get("guest_config") or "")
    if not guest_config:
        raise PveRestoreError(f"Restore point {point_id} holds no guest configuration for PVE to restore the VM from")
    disks = [disk for disk in manifest.get("disks") or [] if isinstance(disk, dict) and disk.get("drive")]
    if not disks:
        raise PveRestoreError(f"Restore point {point_id} records no disks to restore")
    recorded = map_lines(guest_config)
    unknown = sorted(set(recorded) - {disk["drive"] for disk in disks})
    if unknown:
        raise PveRestoreError(
            f"The guest configuration of restore point {point_id} restores {', '.join(unknown)}, which the point "
            "holds no backup of"
        )
    repository = REPOSITORIES.get(str(parameters.get("repository_id") or ""))
    if not repository:
        raise PveRestoreError("The repository of this restore point is no longer registered")
    encryption_key = str(parameters.get("encryption_key") or "").strip()
    tool_timeout_seconds = _resolve_tool_timeout_seconds(parameters)

    mode = "in_place" if str(parameters.get("restore_mode") or "") == "in_place" else "new_vm"
    mode_label = "In-place" if mode == "in_place" else "Out-of-place"
    point_created = str(restore_point_taken_at(point) or manifest.get("created_at") or "")
    point_copied = restore_point_copied_at(point)
    source_vmid = str(manifest.get("vm_external_id") or vm_config.get("vmid") or "")
    source_name = str(manifest.get("vm_name") or parameters.get("source_vm_name") or source_vmid)
    target_name = source_name if mode == "in_place" else str(parameters.get("target_vm_name") or source_name)
    power_on = bool(parameters.get("power_on"))
    if vm_name_problem(target_name):
        raise PveRestoreError(vm_name_problem(target_name))

    points = _resolve_point_chain(point)
    manifests = [manifest if item is point else _load_manifest(item) for item in points]
    chains = {disk["drive"]: disk_chain(points, manifests, disk["drive"], repository) for disk in disks}
    common_path, qualified = qualified_chains(chains)
    sizes = {drive_device(disk["drive"]): int(disk.get("capacity_bytes") or 0) for disk in disks}
    total_bytes = sum(sizes.values())
    adapters = adapter_targets(vm_config, parameters) if mode == "new_vm" else []
    connect = parameters.get("connect_nics", True) is not False

    warnings: list[str] = []
    stop = {"requested": False}

    def emit(stage: str, progress: int, message: str, **extra: object) -> None:
        try:
            level = extra.pop("log_level", None)
            if level == "warn":
                warnings.append(message)
                logger.warning("%s", message)
                _emit(progress_callback, stage, progress, message, log_level="warn", **extra)
            else:
                _emit(progress_callback, stage, progress, message, **({"log_level": level} if level else {}), **extra)
        except TaskStopRequested:
            stop["requested"] = True

    def stopped() -> bool:
        return stop["requested"] or cancel_requested(task_id)

    emit(
        "prepare",
        3,
        f"{mode_label} recovery of {source_name} ({source_vmid}) from restore point {point_id} taken {point_created}"
        + (f" (copied {point_copied})" if point_copied else "")
        + (f" as new VM {target_name}" if mode == "new_vm" else f", replacing VM {source_vmid}"),
    )
    emit(
        "prepare",
        4,
        f"{len(disks)} disk(s), {_gib(total_bytes)}: "
        + ", ".join(f"{disk['drive']} from {len(chains[disk['drive']])} backup(s)" for disk in disks),
    )
    if parameters.get("disk_type"):
        emit(
            "prepare",
            4,
            f"Proxmox VE storages decide how a disk is provisioned, so disk type {parameters['disk_type']} is not "
            "applied",
            log_level="warn",
        )

    node = ""
    target_vmid = ""
    created = False
    left_on_node = ""
    stalled = ""
    run_state: dict[str, Any] = {}
    left_out: set[str] = set()
    original_config: dict[str, Any] | None = None
    try:
        with PveNode.from_record(hypervisor, reload=lambda: _current_record(hypervisor)) as cluster:
            if unrecorded:
                resumed = _find_unrecorded(cluster, earlier_run, task_id, emit)
            if resumed is not None:
                node = str(resumed.get("node") or "")
                target_vmid = str(resumed.get("target_vmid") or "")
                created = bool(resumed.get("created_vm"))
                run_state = dict(resumed)
                storages = dict(resumed.get("storages") or {})
                emit(
                    "prepare",
                    15,
                    f"Following restore task {resumed['upid']} on node {node} again after the server restarted",
                )
            else:
                if mode == "in_place":
                    try:
                        located = cluster.locate_vm(source_vmid)
                    except PveError as exc:
                        raise PveRestoreError(
                            f"In-place recovery replaces VM {source_vmid}, which is no longer in the cluster; restore "
                            "it as a new VM"
                        ) from exc
                    node = str(located.get("node") or "")
                    current = cluster.vm_config(node, source_vmid)
                    original_config = saved_config(current) or None
                    current_name = str(current.get("name") or located.get("name") or "")
                    backup_uid = guest_config_identity_uid(guest_config)
                    current_uid = identity_uid(current.get("meta"))
                    if backup_uid and current_uid and backup_uid != current_uid:
                        raise PveRestoreError(
                            f"In-place recovery replaces VM {source_vmid}, which now holds another VM: PVE identifies "
                            f"it as uid {current_uid}, while the backed-up {source_name} had uid {backup_uid}, so PVE "
                            f"would not restore over it. VM {source_vmid} is left as it is; restore the backup as a new "
                            "VM"
                        )
                    unlocked = {key: value for key, value in current.items() if key != "lock"}
                    shell_left = failed_restore_shell(unlocked, guest_config_smbios_uuid(guest_config))
                    if shell_left and current.get("lock"):
                        raise PveRestoreError(
                            f"{source_name} ({source_vmid}) is locked ({current['lock']}) by PVE and has no name and no "
                            "disks, as while an in-place restore replaces it or after one was cut short. When no PVE task "
                            f"of VM {source_vmid} runs, run qm unlock {source_vmid} on the node, then restore it again"
                        )
                    if shell_left:
                        original_config = earlier_saved_config(str(task.get("hypervisor_id") or ""), source_vmid)
                        emit(
                            "prepare",
                            13,
                            f"VM {source_vmid} has no name and no disks, as a failed in-place restore leaves it; "
                            f"restoring {source_name} over it",
                        )
                    elif current_name != source_name:
                        raise PveRestoreError(
                            f"In-place recovery replaces VM {source_vmid}, which is now named {current_name}, not "
                            f"{source_name} as when it was backed up. Restore it as a new VM, or rename the VM back "
                            "if it is the same one"
                        )
                    if str(current.get("protection") or "") == "1":
                        raise PveRestoreError(
                            f"{source_name} ({source_vmid}) is protected; PVE does not restore over it"
                        )
                    if current.get("lock"):
                        raise PveRestoreError(f"{source_name} ({source_vmid}) is locked ({current['lock']}) by PVE")
                    target_vmid = source_vmid
                    storages = disk_targets(disks, parameters, current)
                    _check_bridges(cluster, node, adapter_targets(vm_config, {}), in_place=True)
                else:
                    node = str(parameters.get("target_host_name") or parameters.get("target_host") or "")
                    online = {
                        str(item.get("name")): bool(item.get("online"))
                        for item in cluster.cluster_status()
                        if item.get("type") == "node"
                    }
                    if node not in online:
                        raise PveRestoreError(f"Node {node} is not part of this Proxmox VE cluster")
                    if not online[node]:
                        raise PveRestoreError(f"Node {node} is offline")
                    taken = cluster.vms_named(target_name)
                    if taken:
                        raise PveRestoreError(
                            f"A VM named {target_name} already exists in Proxmox VE ("
                            + ", ".join(f"VM {vm['vmid']} on node {vm['node']}" for vm in taken)
                            + "); it is left as it is and no VM is created. Restore under another name"
                        )
                    storages = disk_targets(disks, parameters, None)
                    _check_bridges(cluster, node, adapters)
                for disk in [disk for disk in disks if is_passthrough(disk)]:
                    if mode == "in_place":
                        left_out.add(disk["drive"])
                        storages.pop(disk["drive"], None)
                        emit(
                            "validate",
                            6,
                            f"{disk['drive']} is a physical disk ({disk['datastore_path']}); an in-place restore "
                            "leaves it as it is, without the backup's data of it",
                            log_level="warn",
                        )
                    else:
                        emit(
                            "validate",
                            6,
                            f"{disk['drive']} was a physical disk ({disk['datastore_path']}); the new VM gets it as a "
                            f"volume on {storages[disk['drive']]}",
                            log_level="warn",
                        )
                disks = [disk for disk in disks if disk["drive"] not in left_out]
                if not disks:
                    raise PveRestoreError(
                        f"{source_name} has only physical disks, which an in-place restore leaves as they are; restore "
                        "it as a new VM"
                    )
                sizes = {drive_device(disk["drive"]): int(disk.get("capacity_bytes") or 0) for disk in disks}
                total_bytes = sum(sizes.values())
                _check_storages(cluster, node, storages)
                emit(
                    "validate",
                    6,
                    "Disks go to "
                    + ", ".join(f"{drive} -> {storage}" for drive, storage in storages.items())
                    + f" on node {node}",
                )
                if adapters:
                    emit(
                        "validate",
                        7,
                        "Network mapping: "
                        + ", ".join(
                            f"{adapter['label']} ({adapter['source_network'] or 'no bridge'}) -> "
                            f"{adapter['target_network'] or 'no bridge'}"
                            for adapter in adapters
                        )
                        + ("" if connect else ", links down"),
                    )

            node_address = str(cluster.access.node(node).get("address") or node)
            shell = cluster.shell(node)
            ctime = int((resumed or {}).get("ctime") or point_ctime(point))
            archive = archive_name(source_vmid, ctime)
            lock = _archive_lock(str(hypervisor.get("id")), node, archive)
            waiting = f"Waiting for another restore of this restore point on node {node} to end"
            if not _acquire(lock, stopped, lambda: emit("prepare", 9, waiting)):
                raise TaskStopRequested("Session stop requested")
            offer: SecretsOffer | None = None
            try:
                if resumed is None:
                    version = ensure_package(
                        shell,
                        node,
                        package_path(),
                        lambda message: emit("prepare", 10, message),
                        lambda message: emit(
                            "prepare",
                            10,
                            message,
                            log_level="warn",
                            warning={"code": "helper_mismatch", "message": message, "vm_name": target_name},
                        ),
                    )
                    emit("prepare", 11, f"Node {node} has abr-pve-backup {version}")
                    moved = own_storage(cluster, shell, str(hypervisor.get("id") or ""))
                    if moved:
                        emit("prepare", 11, moved)
                    _check_nbd_devices(shell, node)
                    run_repository, secrets = node_repository(repository, common_path, node_address)
                    problem = repository_problem(
                        shell,
                        node,
                        run_repository,
                        secrets,
                        repository_name(repository),
                        lambda message, **extra: emit("prepare", 12, message, **extra),
                        repository,
                        Path(common_path),
                        writes=False,
                    )
                    if problem:
                        raise PveRestoreError(problem)
                    if encryption_key:
                        secrets["key"] = encryption_key
                    restored_config = restore_guest_config(
                        guest_config,
                        name=target_name if mode == "new_vm" else None,
                        storages=storages,
                        bridges={adapter["label"]: adapter["target_network"] for adapter in adapters},
                        link_down=mode == "new_vm" and not connect,
                        left_out=left_out,
                    )
                    _check_room(
                        cluster,
                        node,
                        storages,
                        parameters.get("disk_room") or {},
                        source_vmid if mode == "in_place" else None,
                    )
                    if mode == "in_place":
                        replicated = replication_ends(cluster, source_vmid, source_name)
                        if replicated:
                            emit(
                                "prepare",
                                13,
                                replicated,
                                log_level="warn",
                                warning={"code": "pve_replication_ends", "message": replicated, "vm_name": source_name},
                            )
                        _stop_vm(cluster, node, source_vmid, source_name, emit)
                        emit(
                            "prepare",
                            15,
                            f"PVE removes the drives of {source_name} and replaces its configuration before it writes "
                            "the restored ones; if the restore fails, its configuration is put back, not its drives",
                        )
                    if stopped():
                        raise TaskStopRequested("Session stop requested")
                    for attempt in range(1, NEW_VM_ATTEMPTS + 1):
                        if mode == "new_vm":
                            target_vmid = cluster.next_vm_id()
                        run = build_run_file(
                            run_id=task_id,
                            task_user=cluster.access.token_id,
                            storage=cluster.access.storage,
                            archive=archive,
                            target_vmid=target_vmid,
                            guest_config=restored_config,
                            firewall_config=vm_config.get("firewall_config"),
                            repository=run_repository,
                            secrets=secrets,
                            disks=disks,
                            chains=qualified,
                            digests=chain_digests(chains),
                            now=datetime.now(timezone.utc),
                        )
                        # The secrets stay out of the run file: the node helper keeps them for the task of this target
                        # VM alone, so each attempt offers them anew.
                        offered = run.pop("secrets", None) or {}
                        if not offered:
                            run["secrets"] = {}
                        run_storage = cluster.access.storage
                        base = run_base(source_vmid, ctime, run_storage)
                        _remove_run_files(shell, source_vmid, ctime, run_storage)
                        shell.helper.put_run(f"{base}.json", json.dumps(run, indent=2))
                        offer = shell.helper.offer_secrets(base, offered) if offered else None
                        options = {"force": 1} if mode == "in_place" else {"unique": 1}
                        _record_run(
                            progress_callback,
                            {
                                "kind": "restore",
                                "state": STARTING,
                                "node": node,
                                "target_vmid": target_vmid,
                                "created_vm": mode == "new_vm",
                                "ctime": ctime,
                                "run_id": task_id,
                                "storage": run_storage,
                                "storages": storages,
                                "prepared_at": time.time(),
                                **({"original_config": original_config} if original_config else {}),
                            },
                        )
                        try:
                            upid = cluster.api.start_task(
                                f"/nodes/{quote(node, safe='')}/qemu",
                                vmid=target_vmid,
                                archive=f"{cluster.access.storage}:{archive}",
                                **options,
                            )
                        except BaseException as exc:
                            if offer is not None:
                                offer.close()
                                offer = None
                            _remove_run_files(shell, source_vmid, ctime, run_storage)
                            if not isinstance(exc, PveApiError):
                                raise
                            # Another VM took the ID between the question and the start.
                            if mode == "new_vm" and "already exists" in str(exc) and attempt < NEW_VM_ATTEMPTS:
                                continue
                            raise
                        break
                    created = mode == "new_vm"
                    run_state = {
                        "kind": "restore",
                        "upid": upid,
                        "node": node,
                        "target_vmid": target_vmid,
                        "created_vm": created,
                        "ctime": ctime,
                        "run_id": task_id,
                        "storage": run_storage,
                        "storages": storages,
                        "started_at": utc_now(),
                        **({"original_config": original_config} if original_config else {}),
                    }
                    _record_run(progress_callback, run_state)
                    emit(
                        "transfer",
                        18,
                        f"Started restore task {upid} on node {node}, to "
                        + (f"new VM {target_vmid}" if created else f"VM {target_vmid}"),
                    )
                log = RestoreLog(
                    sizes, emit, copying=str(run_state.get("copying") or ""), stall_seconds=tool_timeout_seconds
                )
                log.lines = int(run_state.get("log_lines") or 0)

                def on_line(text: str) -> None:
                    copying = log.current
                    log.line(text)
                    if log.lines % 100 == 0 or log.current != copying:
                        run_state["copying"] = log.current
                        _record_run(progress_callback, {**run_state, "log_lines": log.lines})

                def should_stop() -> bool:
                    nonlocal stalled
                    if stopped():
                        return True
                    if not stalled:
                        stalled = log.stalled()
                        if stalled:
                            emit("transfer", log.progress(), f"{stalled}; stopping the restore task", log_level="warn")
                    return bool(stalled)

                status = cluster.api.wait_task(
                    str(run_state["upid"]), on_log=on_line, should_stop=should_stop, log_start=log.lines
                )
                run_state.update(
                    {"finished_at": utc_now(), "restore_ok": task_succeeded(status), "log_lines": log.lines}
                )
                _record_run(progress_callback, run_state)
                # A run abr-core recorded before servers had storages of their own ran on the shared one.
                run_storage = str(run_state.get("storage") or SHARED_STORAGE)
                result = _read_result(shell, source_vmid, ctime, str(run_state.get("run_id") or task_id), run_storage)
                # Before the run files go: the helper finds the run's VM by them.
                if not task_succeeded(status):
                    left_on_node = clean_restore(shell, node, run_base(source_vmid, ctime, run_storage), result, emit)
                _remove_run_files(shell, source_vmid, ctime, run_storage)
            finally:
                if offer is not None:
                    offer.close()
                lock.release()

            if not task_succeeded(status):
                note = (
                    _in_place_failed(cluster, node, target_vmid, source_name, run_state.get("original_config"))
                    if mode == "in_place"
                    else ""
                )
                left = f". {left_on_node}" if left_on_node else ""
                if stopped():
                    raise TaskStopRequested("Session stop requested" + note + left)
                reason = _failure(status, result, log.errors)
                cause = reason
                if stalled:
                    # An error of qemu-img may only come from the stop, so it is not named
                    lost, _ = lost_repository(shell, node, repository, common_path, node_address, emit)
                    cause = f"{stalled}, so it was stopped. " + (
                        lost or stalled_advice(node, repository_name(repository), storages, log.current)
                    )
                elif copy_failed(reason, log.errors):
                    lost, reachable = lost_repository(shell, node, repository, common_path, node_address, emit)
                    damage, whole = damaged_layer(repository, chains, encryption_key, emit)
                    if log.copy_error and not (lost and log.copy_error.reading):
                        lost = interrupted_copy(
                            log.copy_error,
                            node,
                            target_vmid,
                            repository_name(repository),
                            run_state.get("storages") or {},
                            reachable=reachable,
                        )
                    if damage:
                        cause = f"{damage}. PVE reported: {reason}"
                    elif lost:
                        cause = ("the backup data is whole; " if whole else "") + f"{lost}. PVE reported: {reason}"
                raise PveRestoreError(f"The restore to VM {target_vmid} on node {node} failed: " + cause + note + left)
            for warning in (result or {}).get("warnings") or []:
                emit("finalize", 91, f"The provider warned: {warning}", log_level="warn")
            if log.errors and not stopped():
                emit(
                    "finalize",
                    91,
                    f"The restore task reported errors although it completed: {'; '.join(log.errors[:3])}",
                    log_level="warn",
                )
            # The VM is complete; nothing below undoes it.
            created = False

            power_state = "stopped"
            if power_on:
                emit("finalize", 93, f"Starting {target_name} ({target_vmid})")
                try:
                    started = _run_task(cluster, f"{_vm_path(node, target_vmid)}/status/start")
                except PveApiError as exc:
                    started = {"status": "stopped", "exitstatus": str(exc)}
                if task_succeeded(started):
                    power_state = "running"
                else:
                    emit(
                        "finalize",
                        94,
                        f"{target_name} ({target_vmid}) is restored but did not start: {task_error(started)}",
                        log_level="warn",
                    )

        try:
            from python.srv.services.engine import inventory_admin

            inventory_admin.schedule_inventory_discovery(str(task["hypervisor_id"]), force=True)
        except Exception:
            logger.warning(
                "Failed to schedule the inventory rescan after restore session %s; run `abr inventory rescan` so the "
                "inventory shows %s",
                task_id,
                target_name,
                exc_info=True,
            )
        duration = time.time() - start_time
        summary = (
            f"{mode_label} recovery of {source_name} completed: {target_name} ({target_vmid}) on node {node}, "
            f"{len(disks)} disk(s), {_gib(total_bytes)}, in {duration:.1f}s"
            + (f", {len(warnings)} warning(s)" if warnings else "")
        )
        logger.info("Session %s: %s", task_id, summary)
        restored_chains = {disk["drive"]: chains[disk["drive"]] for disk in disks}
        capacities = {disk["drive"]: int(disk.get("capacity_bytes") or 0) for disk in disks}
        read_bytes = chain_bytes(restored_chains, capacities, "stored_bytes")
        written_bytes = chain_bytes(restored_chains, capacities, "logical_bytes")
        emit("finalize", 98, summary, processed_bytes=read_bytes, transferred_bytes=written_bytes)
        return {
            "operation": "restore",
            "worker_mode": WORKER_MODE,
            "hypervisor_kind": HYPERVISOR_KIND,
            "restore_mode": mode,
            "restore_point_id": point_id,
            "restore_point_created_at": point_created,
            "identity_preserved": mode == "in_place",
            "source_vm_name": source_name,
            "source_vm_id": source_vmid,
            "target_vm_name": target_name,
            "target_vm_id": target_vmid,
            "target_host_name": node,
            "target_datastore_name": str(parameters.get("target_datastore_name") or next(iter(storages.values()), "")),
            "datastore_map": storages,
            "network_adapters": adapters or None,
            "disk_count": len(disks),
            "disks": [
                {
                    "drive": disk["drive"],
                    "storage": storages.get(disk["drive"]),
                    "capacity_bytes": int(disk.get("capacity_bytes") or 0),
                    "backups": len(chains[disk["drive"]]),
                }
                for disk in disks
            ],
            "power_on": power_on,
            "power_state": power_state,
            "processed_bytes": read_bytes,
            "transferred_bytes": written_bytes,
            "pve_run": run_state,
            "duration_seconds": round(duration, 3),
            "warnings": warnings,
            "finished_at": utc_now(),
        }
    except TaskStopRequested as exc:
        left = _undo(hypervisor, node, target_vmid, created)
        logger.info("Proxmox VE restore session %s stopped", task_id)
        raise TaskStopRequested(
            "; ".join(part for part in (str(exc) or "Session stop requested", left) if part)
        ) from None
    except Exception as exc:
        logger.exception(
            "Proxmox VE restore session %s (%s recovery of %s from restore point %s) failed after %.1fs",
            task_id,
            mode_label.lower(),
            source_name,
            point_id,
            time.time() - start_time,
        )
        left = _lost_task(hypervisor, run_state, node, target_vmid, created) or _undo(
            hypervisor, node, target_vmid, created
        )
        message = str(exc)
        if left:
            message += f". {left}"
        if isinstance(exc, (PveRestoreError, PveError, PveApiError, SshError, PveSetupError, VCenterBackupError)):
            raise PveRestoreError(message) from exc
        raise


def _current_record(hypervisor: dict[str, Any]) -> dict[str, Any]:
    """The inventory's record as the catalog holds it now, with the API token a setup may have replaced meanwhile."""
    return HYPERVISORS.get(str(hypervisor.get("id") or "")) or hypervisor


def _lost_task(hypervisor: dict[str, Any], run_state: dict[str, Any], node: str, vmid: str, created: bool) -> str:
    """For a session that lost its restore task, what PVE says of the task now: why its VM is left alone while the
    task may run or after it restored the VM, or nothing for a task that failed, whose new VM may go."""
    upid = str(run_state.get("upid") or "")
    if not upid or "restore_ok" in run_state:
        return ""
    advice = "remove the VM if the restore fails" if created else "check the VM once it ends"
    try:
        with PveNode.from_record(_current_record(hypervisor)) as again:
            status = again.api.task_status(upid)
    except Exception as exc:  # noqa: BLE001  (the VM stays whatever went wrong asking)
        return (
            f"Restore task {upid} on node {node} may still run, and PVE could not tell ({exc}): VM {vmid} is left "
            f"as it is; check the task, and {advice}"
        )
    if status.get("status") == "running":
        return f"Restore task {upid} still runs on node {node}: VM {vmid} is left to it; check the task, and {advice}"
    if task_succeeded(status):
        return (
            f"Restore task {upid} on node {node} ended OK after this session lost it: VM {vmid} is restored, but "
            "AltaStor did not check it"
        )
    return ""


def _undo(hypervisor: dict[str, Any], node: str, vmid: str, created: bool) -> str:
    """Removes the VM a restore created and did not finish, over a connection of its own."""
    if not created or not node or not vmid:
        return ""
    try:
        with PveNode.from_record(_current_record(hypervisor)) as again:
            return _destroy_vm(again, node, vmid) or f"VM {vmid} the restore had created was removed"
    except Exception as exc:
        return f"VM {vmid} the restore created on node {node} could not be removed ({exc}); remove it by hand"
