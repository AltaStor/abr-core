# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The chain of each disk of a restore point, and the parameters nbdkit-abr-plugin serves it with on this server.

A restore point's manifest lists the disks it holds. The data of one disk at that point is the chain of its backups:
its newest full backup up to the point, then the incrementals on top of it, oldest first. The backups of one chain
lie in the folders of several sessions, and one session can hold a full backup of one disk among incrementals of the
others, so each disk's chain is worked out on its own, for vSphere, Hyper-V and Proxmox VE alike, and for backup
copies, which are restore points of their own repository.

A disk is found in the older manifests by the strongest identity both entries carry: the disk's UUID, then the PVE
drive, the backup's name, the datastore path and, last, the index. A point without the disk ends its chain, since a
disk added again later starts with a full backup. An entry without a store mode starts a chain only in a full point,
since vSphere's full backups record none.

File-level restore reads the chains through nbdkit-abr-plugin on this server: from a folder of a local repository,
from the mount point of an SMB repository, which is mounted first when this server manages it, or from S3. The
decryption key and the S3 secret key are kept apart from the parameters, for the caller to pass on pipes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from python.srv.core.mongo_db_wrapper import BACKUPS, catalog_records
from python.srv.core.storage_tool import (
    chain_source_names,
    disk_tool_takes_index_digests,
    extract_s3_config,
    index_digest_args,
    is_file_repository,
    is_s3_repository,
    s3_chain_read_settings,
    session_data_folder,
)
from python.srv.services.share_mount import ShareNotMountedError, ensure_share_mounted
from python.srv.services.synthetic_full import FULL_EXECUTION_TYPES, starts_disk_chain

PLACEHOLDER_UUIDS = frozenset({"", "n/a", "none", "null", "unknown"})
METADATA_ONLY_MODES = frozenset({"query-only", "metadata-fallback"})
# PVE drives that hold firmware state, not file systems.
FIRMWARE_DRIVES = ("efidisk", "tpmstate")


class RestoreChainError(RuntimeError):
    pass


@dataclass(frozen=True)
class ChainLayer:
    """One backup of a disk's chain: the session folder that holds it, a folder of this server or a prefix in the
    bucket, its name there, and the digest of its index when the point's manifest records one."""

    point_id: str
    folder: str
    name: str
    store_mode: str
    index_digest: str = ""


@dataclass(frozen=True)
class DiskChain:
    """One disk of a restore point and the backups that make it up, oldest first.

    name is unique within the point: the drive of a PVE disk, the slot of a Hyper-V one, the label of a vSphere one.
    """

    name: str
    index: int
    label: str
    capacity_bytes: int
    firmware: bool
    layers: tuple[ChainLayer, ...]

    def source(self) -> tuple[str, list[str]]:
        """The folder the layers have in common, and each layer's name below it, as the plugin's chain takes them."""
        return chain_source_names([layer.folder for layer in self.layers], [layer.name for layer in self.layers])


@dataclass(frozen=True)
class PluginArguments:
    """nbdkit-abr-plugin's parameters for one disk, without its secrets.

    secrets maps a parameter, key or secret-key, to its value, which the caller passes on a pipe as PARAMETER=-FD.
    The read mode and the cache are the caller's to add.
    """

    parameters: tuple[str, ...]
    secrets: Mapping[str, str] = field(default_factory=dict)


# ---- the points and manifests of the chain ---------------------------------------------------------------------


def _point_by_id(point_id: str) -> dict[str, Any] | None:
    point = BACKUPS.get(point_id)
    if isinstance(point, dict):
        return point
    return next(
        (item for item in catalog_records(BACKUPS) if isinstance(item, dict) and str(item.get("id") or "") == point_id),
        None,
    )


def restore_point_chain(point: dict[str, Any]) -> list[dict[str, Any]]:
    """The restore point and the points it builds on, oldest first, by their parents in the catalog."""
    points: list[dict[str, Any]] = []
    seen: set[str] = set()
    current: dict[str, Any] | None = point
    while current is not None:
        point_id = str(current.get("id") or "")
        if not point_id:
            raise RestoreChainError(f"The chain of restore point {point.get('id')} holds a point without an ID")
        if point_id in seen:
            raise RestoreChainError(f"The chain of restore point {point.get('id')} returns to point {point_id}")
        seen.add(point_id)
        points.append(current)
        parent_id = str(current.get("parent_point_id") or "")
        if not parent_id:
            break
        current = _point_by_id(parent_id)
        if current is None:
            raise RestoreChainError(
                f"Restore point {point_id} builds on restore point {parent_id}, which is no longer in the catalog"
            )
    points.reverse()
    return points


def _manifest_path(point: dict[str, Any], given: str = "") -> str:
    artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
    return given or str(artifact.get("manifest_path") or "")


def _load_manifest(point: dict[str, Any], manifest_path: str, repository: Mapping[str, Any] | None = None) -> dict[str, Any]:
    from python.srv.services import session_manifests

    placement = {"manifest_path": manifest_path} if manifest_path else None
    try:
        return session_manifests.restore_manifest(
            point, placement=placement, repository=dict(repository) if repository else None
        )
    except (session_manifests.ManifestNotFound, session_manifests.ManifestUnreadable) as exc:
        raise RestoreChainError(f"The manifest of restore point {point.get('id')} cannot be read: {exc}") from exc


# ---- disks ---------------------------------------------------------------------------------------------------------


def _identity(disk: Mapping[str, Any], key: str) -> str:
    value = str(disk.get(key) or "").strip()
    if key == "uuid" and value.lower() in PLACEHOLDER_UUIDS:
        return ""
    return value


def same_disk(entry: Mapping[str, Any], wanted: Mapping[str, Any]) -> bool:
    """Whether two manifests' entries describe one disk, by the strongest identity both of them carry."""
    for key in ("uuid", "drive", "abr_backup_name", "datastore_path"):
        found, sought = _identity(entry, key), _identity(wanted, key)
        if found and sought:
            return found == sought
    return entry.get("index") is not None and entry.get("index") == wanted.get("index")


def _disk_entries(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [disk for disk in manifest.get("disks") or [] if isinstance(disk, dict)]


def _starts_chain(entry: Mapping[str, Any], point: Mapping[str, Any], manifest: Mapping[str, Any]) -> bool:
    if starts_disk_chain(dict(entry)):
        return True
    if str(entry.get("store_mode") or "").strip():
        return False
    point_type = str(point.get("execution_type") or manifest.get("resolved_backup_type") or "")
    return point_type in FULL_EXECUTION_TYPES or str(manifest.get("backup_mode") or "") == "full"


def _disk_name(disk: Mapping[str, Any], index: int) -> str:
    for key in ("drive", "slot", "disk_label"):
        value = str(disk.get(key) or "").strip()
        if value:
            return value
    return f"disk {index}"


def _capacity_bytes(disk: Mapping[str, Any]) -> int:
    try:
        if disk.get("capacity_bytes"):
            return int(disk["capacity_bytes"])
        return int(round(float(disk.get("capacity_gb") or 0) * (1 << 30)))
    except (TypeError, ValueError):
        return 0


def _layer(
    entry: Mapping[str, Any],
    point: Mapping[str, Any],
    manifest: Mapping[str, Any],
    manifest_path: str,
    repository: Mapping[str, Any],
    name: str,
) -> ChainLayer:
    point_id = str(point.get("id") or "")
    store_mode = str(entry.get("store_mode") or "").strip().lower()
    if store_mode in METADATA_ONLY_MODES or entry.get("query_changed_areas_only"):
        raise RestoreChainError(
            f"Restore point {point_id} holds only the changed areas of disk {name}, not their data, so the disk "
            "cannot be read from it"
        )
    folder = str(entry.get("abr_path") or "").strip()
    backup_name = str(entry.get("abr_backup_name") or "").strip()
    if not folder or not backup_name:
        raise RestoreChainError(f"Restore point {point_id} records no stored backup of disk {name}")
    # A session folder moved with its repository is where the catalog finds the point now.
    from python.srv.services import session_manifests

    if manifest_path and not is_s3_repository(dict(repository)):
        folder = session_data_folder(dict(manifest), manifest_path, folder)
    elif not manifest_path:
        folder = session_manifests.relocated_disk_folder(dict(manifest), dict(point), folder, dict(repository))
    return ChainLayer(
        point_id=point_id,
        folder=folder,
        name=backup_name,
        store_mode=store_mode,
        index_digest=session_manifests.recorded_index_digest(dict(manifest), dict(entry)),
    )


def disk_chains(point: dict[str, Any], repository: Mapping[str, Any], *, manifest_path: str = "") -> list[DiskChain]:
    """The chain of each disk of the restore point, in the order of its manifest.

    manifest_path names the point's manifest in the repository it is read from, when that is not the one the point
    records. Raises RestoreChainError when a disk's chain has no full backup to start from, or a point of it cannot
    be read.
    """
    points = restore_point_chain(point)
    paths = [_manifest_path(item, manifest_path if item is points[-1] else "") for item in points]
    manifests = [_load_manifest(item, path, repository) for item, path in zip(points, paths)]
    wanted_disks = _disk_entries(manifests[-1])
    if not wanted_disks:
        raise RestoreChainError(f"Restore point {point.get('id')} records no disks")

    chains: list[DiskChain] = []
    for position, wanted in enumerate(wanted_disks, start=1):
        index = int(wanted.get("index") or position)
        name = _disk_name(wanted, index)
        if name in {chain.name for chain in chains}:
            name = f"{name} #{index}"
        # Entries of the disk since its newest full backup; an incremental with no full under it is left out.
        picked: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]] = []
        for item, manifest, path in zip(points, manifests, paths):
            entry = next((disk for disk in _disk_entries(manifest) if same_disk(disk, wanted)), None)
            if entry is None:
                picked = []
            elif _starts_chain(entry, item, manifest):
                picked = [(entry, item, manifest, path)]
            elif picked:
                picked.append((entry, item, manifest, path))
        if not picked:
            raise RestoreChainError(
                f"The chain of restore point {point.get('id')} holds no full backup of disk {name} to start from"
            )
        chains.append(
            DiskChain(
                name=name,
                index=index,
                label=str(wanted.get("disk_label") or name),
                capacity_bytes=_capacity_bytes(wanted),
                firmware=str(wanted.get("drive") or "").startswith(FIRMWARE_DRIVES),
                layers=tuple(_layer(*item, repository, name) for item in picked),
            )
        )
    return chains


# ---- nbdkit-abr-plugin ---------------------------------------------------------------------------------------------


def _boolean(value: bool) -> str:
    return "true" if value else "false"


def _s3_parameters(repository: Mapping[str, Any]) -> tuple[list[str], dict[str, str]]:
    config = extract_s3_config(dict(repository))
    bucket = str(config.get("bucket") or "").strip()
    if not bucket:
        raise RestoreChainError(f"S3 repository {repository.get('name') or repository.get('id')} names no bucket")
    parameters = ["mode=s3", f"folder={bucket}"]
    if config.get("endpoint_url"):
        parameters.append(f"endpoint={str(config['endpoint_url']).rstrip('/')}")
    if config.get("region"):
        parameters.append(f"region={config['region']}")
    if config.get("access_key"):
        parameters.append(f"access-key={config['access_key']}")
    if config.get("profile"):
        parameters.append(f"aws-profile={config['profile']}")
    parameters.append(f"path-style={_boolean(bool(config.get('path_style')))}")
    parameters.append(f"verify-tls={_boolean(bool(config.get('verify_tls', True)))}")
    threads, ahead = s3_chain_read_settings()
    parameters.extend([f"threads={threads}", f"read-ahead={ahead}"])
    secrets = {"secret-key": str(config["secret_key"])} if config.get("secret_key") else {}
    return parameters, secrets


def _chain_parameter(chain: DiskChain, names: list[str]) -> str:
    awkward = next((name for name in names if "," in name), None)
    if awkward is not None:
        raise RestoreChainError(
            f"The backup {awkward} of disk {chain.name} has a comma in its name, which the plugin's chain cannot take"
        )
    return "chain=" + ",".join(names)


def plugin_arguments(
    repository: Mapping[str, Any], chains: list[DiskChain], *, key: str | None = None
) -> list[PluginArguments]:
    """nbdkit-abr-plugin's parameters for each disk, in the order of chains, to read them from the repository on
    this server. An SMB repository is mounted first when this server manages its mount.

    key is the decryption key of the restore point, checked by the caller.
    """
    name = str(repository.get("name") or repository.get("id") or "repository")
    if is_s3_repository(dict(repository)):
        base, secrets = _s3_parameters(repository)
    elif is_file_repository(dict(repository)):
        try:
            ensure_share_mounted(dict(repository))
        except ShareNotMountedError as exc:
            raise RestoreChainError(str(exc)) from None
        base, secrets = [], {}
    else:
        raise RestoreChainError(f"Repository {name} is not a folder, an SMB share or S3, so its chains cannot be read")
    if key:
        secrets = {**secrets, "key": key}

    compares_digests = disk_tool_takes_index_digests()
    arguments: list[PluginArguments] = []
    for chain in chains:
        folder, names = chain.source()
        if is_s3_repository(dict(repository)):
            parameters = [*base, *([f"path={folder}"] if folder else [])]
        elif folder:
            parameters = [f"folder={folder}"]
        else:
            raise RestoreChainError(
                f"The backups of disk {chain.name} lie in folders with nothing in common, "
                f"{', '.join(sorted({layer.folder for layer in chain.layers}))}, and the plugin reads a chain from one"
            )
        parameters.append(_chain_parameter(chain, names))
        digests = index_digest_args([layer.index_digest for layer in chain.layers], supported=compares_digests)
        if digests:
            parameters.append(f"index-digest={digests[1]}")
        arguments.append(PluginArguments(parameters=tuple(parameters), secrets=dict(secrets)))
    return arguments
