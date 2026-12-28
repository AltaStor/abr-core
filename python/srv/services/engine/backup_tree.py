# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from python.srv.services import deleted_backups
from python.srv.services.api_errors import api_error
from python.srv.services.backup_mode import (
    restore_point_copied_at,
    restore_point_taken_at,
)
from python.srv.services.engine import common, point_records, server_time
from python.srv.services.engine.constants import POINT_CORRUPT, POINT_DELETING


def _chain_name(points: list[dict[str, Any]]) -> str:
    latest = points[-1]
    return f"{latest.get('job_name') or latest.get('job_id') or 'Unknown Job'} / {latest.get('vm_name') or latest.get('vm_id') or 'Unknown VM'} / {latest.get('repository_name') or 'Unknown Repo'}"


def backup_chain_to_dto(points: list[dict[str, Any]]) -> dict[str, Any]:
    latest = points[-1]
    in_use = [point for point in points if not deleted_backups.in_bin(point)]
    shown = in_use[-1] if in_use else latest
    unhealthy = next(
        (point for point in in_use if _normalize_backup_health(point.get("status")) == "invalid" and not _corrupt_behind(point, shown)),
        None,
    )
    restore_points = [
        {
            "id": point["id"],
            "created_at": point.get("created_at"),
            "taken_at": restore_point_taken_at(point),
            "copied_at": restore_point_copied_at(point),
            "execution_type": point.get("execution_type"),
            "execution_reason": point.get("execution_reason"),
            "gfs_marks": point.get("gfs_marks"),
            "gfs_protected": point.get("gfs_protected"),
            "immutability_expires_at": point.get("immutability_expires_at"),
            "session_lock": point.get("session_lock") if isinstance(point.get("session_lock"), dict) else None,
            "parent_point_id": point.get("parent_point_id"),
            "status": point.get("status"),
            "corruption": point.get("corruption") if point.get("status") == POINT_CORRUPT and isinstance(point.get("corruption"), dict) else None,
            "deletion_requested_at": point.get("deletion_requested_at"),
            "deleted_at": point.get("deleted_at"),
            "deleted_by": point.get("deleted_by"),
            "purge_after": point.get("purge_after"),
            "vm_id": point.get("vm_id"),
            "vm_name": point.get("vm_name"),
            "repository_id": point.get("repository_id"),
            "repository_name": point.get("repository_name"),
            "repository_type": point.get("repository_type"),
            "size_bytes": point_records._restore_point_size_bytes(point),
            # The uncompressed data behind the stored bytes, and what fraction
            # of it the repository actually holds -- both straight from what
            # the mover counted, absent on points written before it reported.
            "logical_size_bytes": point.get("logical_size_bytes"),
            "compression_ratio": point.get("compression_ratio"),
            "compression_level": point.get("compression_level"),
            "encryption_enabled": point.get("encryption_enabled"),
            "consistency": point.get("consistency"),
            "consistency_reason": point.get("consistency_reason"),
            "skipped_disks": point_records._restore_point_artifact(point).get("skipped_disks") or [],
            "copy_source": point.get("copy_source") if isinstance(point.get("copy_source"), dict) else None,
            "session_id": (point.get("origin") or {}).get("task_id") if isinstance(point.get("origin"), dict) else None,
            "session": point_records._restore_point_artifact(point).get("session"),
            "server_id": point.get("server_id"),
            "manifest_pending": bool(point.get("manifest_pending")),
            "manifest_error": point.get("manifest_error") if point.get("manifest_pending") else None,
            "recovered": point.get("recovered") if isinstance(point.get("recovered"), dict) else None,
            "details": point.get("details") if isinstance(point.get("details"), dict) else None,
        }
        for point in points
    ]
    return {
        "id": latest["chain_id"],
        "name": _chain_name(points),
        "job": {"id": latest.get("job_id"), "name": latest.get("job_name")},
        "vm": {"id": latest.get("vm_id"), "name": latest.get("vm_name")},
        "inventory": {"id": latest.get("inventory_id"), "name": latest.get("inventory_name")},
        "repository": {
            "id": latest.get("repository_id"),
            "name": latest.get("repository_name"),
            "type": latest.get("repository_type"),
        },
        "status": (unhealthy or shown).get("status"),
        "restore_point_count": len(points),
        "created_at": points[0].get("created_at"),
        "last_restore_point_at": latest.get("created_at"),
        "latest_execution_type": latest.get("execution_type"),
        "latest_execution_reason": latest.get("execution_reason"),
        "gfs_protected": any(bool(point.get("gfs_protected")) for point in points),
        "pending_deletion": _pending_deletion_summary(points),
        "corrupt": _corruption_summary(points),
        "recycle_bin": deleted_backups.bin_view(points),
        "restore_points": restore_points,
    }


def _corrupt_behind(point: dict[str, Any], latest: dict[str, Any]) -> bool:
    return point.get("status") == POINT_CORRUPT and latest.get("status") != POINT_CORRUPT


def corrupt_point_message(point: dict[str, Any]) -> str:
    corruption = point.get("corruption") if isinstance(point.get("corruption"), dict) else {}
    found = f"{corruption.get('found_by') or 'verification'} on {corruption.get('found_at')}" if corruption.get("found_at") else "verification"
    if corruption.get("kind") == "dependent":
        return (
            f"Restore point is not available for restore: it builds on restore point {corruption.get('damaged_point_id')}, "
            f"whose data {found} found damaged. Restore an earlier point; the job's next run takes an active full"
        )
    if corruption.get("foreign_files"):
        return (
            f"Restore point is not available for restore: {found} found a changed index, or the files of another backup, in its place. "
            f"{corruption.get('message')}"
        )
    return (
        f"Restore point is not available for restore: {found} found its data damaged. Restore an earlier point; "
        "the job's next run takes an active full"
    )


def _corruption_summary(points: list[dict[str, Any]]) -> dict[str, Any] | None:
    marked = [point for point in points if point.get("status") == POINT_CORRUPT]
    if not marked:
        return None
    damaged = [point for point in marked if (point.get("corruption") or {}).get("kind") == "damaged"]
    found = [str((point.get("corruption") or {}).get("found_at") or "") for point in marked]
    return {
        "restore_point_count": len(marked),
        "damaged_point_ids": [str(point.get("id") or "") for point in damaged],
        "found_at": max(found) if any(found) else None,
    }


def _pending_deletion_summary(points: list[dict[str, Any]]) -> dict[str, Any] | None:
    pending = [point for point in points if point.get("status") == POINT_DELETING]
    if not pending:
        return None
    lock_dates = [
        server_time._parse_dt(str(point.get("immutability_expires_at")))
        for point in pending
        if str(point.get("immutability_expires_at") or "").strip()
    ]
    requested = [str(point.get("deletion_requested_at")) for point in pending if point.get("deletion_requested_at")]
    return {
        "restore_point_count": len(pending),
        "requested_at": min(requested) if requested else None,
        "delete_after": max(lock_dates).isoformat() if lock_dates else None,
    }


def list_backup_chains(*, repo_name: str | None = None) -> list[dict[str, Any]]:
    filtered = point_records.grouped_backup_points()
    if repo_name:
        lowered = repo_name.lower()
        filtered = {
            chain_id: points
            for chain_id, points in filtered.items()
            if any(str(point.get("repository_name") or "").lower() == lowered for point in points)
        }
    chains = [backup_chain_to_dto(points) for _chain_id, points in filtered.items()]
    chains.sort(key=lambda item: (str(item.get("last_restore_point_at") or ""), str(item.get("id") or "")), reverse=True)
    return chains


def _normalize_backup_health(value: Any) -> str:
    normalized = str(value or "unknown").strip().lower()
    if normalized in {"available", "completed", "healthy", "success", "ok", "valid"}:
        return "valid"
    if normalized in {"warning", "degraded"}:
        return "warning"
    if normalized in {"missing", "chain_broken", "deleted", "failed", "corrupt", "invalid", "error", "unavailable"}:
        return "invalid"
    return "unknown"


def _aggregate_backup_health(values: list[str]) -> str:
    normalized_values = {_normalize_backup_health(value) for value in values if str(value or "").strip()}
    if not normalized_values:
        return "unknown"
    if normalized_values == {"invalid"}:
        return "invalid"
    if "invalid" in normalized_values:
        return "warning"
    if "warning" in normalized_values:
        return "warning"
    if "valid" in normalized_values:
        return "valid"
    return "unknown"


def _restore_disabled_reason_for_kind(kind: str) -> str:
    if kind == "job":
        return "Select a protected object, backup chain, or restore point to restore."
    return "Select a protected object or restore point to restore."


def _restore_candidate_from_point(point: dict[str, Any]) -> dict[str, Any] | None:
    available = point_records._restore_point_is_available(point)
    summary = {
        "id": point.get("id"),
        "created_at": point.get("created_at"),
        "point_type": point_records._restore_point_type(point),
        "status": point.get("status"),
        "health": _normalize_backup_health(point.get("status")),
        "available": available,
    }
    if not available:
        return None
    payload = {
        "point_id": point.get("id"),
        "backup": point.get("chain_id"),
        "backup_id": point.get("chain_id"),
        "restore_point_id": point.get("id"),
        "repository_id": point.get("repository_id"),
        "repository_name": point.get("repository_name"),
        "repository_type": point.get("repository_type"),
        "inventory_id": point.get("inventory_id"),
        "inventory_name": point.get("inventory_name"),
        "job_id": point.get("job_id"),
        "job_name": point.get("job_name"),
        "protected_object_id": point.get("vm_id"),
        "protected_object_name": point.get("vm_name"),
        "vm_id": point.get("vm_id"),
        "vm_name": point.get("vm_name"),
    }
    return {
        "point": point,
        "summary": summary,
        "payload": payload,
    }


def _new_backup_tree_node(
    *,
    node_id: str,
    kind: str,
    label: str,
    repository_id: str | None = None,
    repository_name: str | None = None,
    inventory_id: str | None = None,
    inventory_name: str | None = None,
    job_id: str | None = None,
    job_name: str | None = None,
    protected_object_id: str | None = None,
    protected_object_name: str | None = None,
    backup_id: str | None = None,
    backup_name: str | None = None,
    restore_point_id: str | None = None,
    timestamp: str | None = None,
    health: str | None = None,
    backup_type: str | None = None,
    can_restore: bool = False,
    disabled_reason: str | None = None,
    restore_payload: dict[str, Any] | None = None,
    latest_restore_point: dict[str, Any] | None = None,
    restore_points_count: int = 0,
) -> dict[str, Any]:
    return {
        "id": node_id,
        "kind": kind,
        "label": label,
        "repository_id": repository_id,
        "repository_name": repository_name,
        "inventory_id": inventory_id,
        "inventory_name": inventory_name,
        "job_id": job_id,
        "job_name": job_name,
        "protected_object_id": protected_object_id,
        "protected_object_name": protected_object_name,
        "backup_id": backup_id,
        "backup_name": backup_name,
        "restore_point_id": restore_point_id,
        "timestamp": timestamp,
        "last_restore_point_at": timestamp,
        "backup_type": backup_type,
        "health": health or "unknown",
        "restore_points_count": restore_points_count,
        "can_restore": can_restore,
        "disabled_reason": disabled_reason,
        "restore_payload": restore_payload,
        "latest_restore_point": latest_restore_point,
        "children": [],
        "_child_index": {},
        "_restore_candidate": None,
    }


def _ensure_backup_tree_child(parent: dict[str, Any], key: str, factory: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    child_index = parent.setdefault("_child_index", {})
    node = child_index.get(key)
    if node is None:
        node = factory()
        child_index[key] = node
        parent.setdefault("children", []).append(node)
    return node


def _finalize_backup_tree_node(node: dict[str, Any]) -> dict[str, Any]:
    children = [_finalize_backup_tree_node(child) for child in node.get("children", [])]
    children.sort(
        key=lambda child: (
            str(child.get("last_restore_point_at") or ""),
            str(child.get("label") or "").lower(),
            str(child.get("id") or ""),
        ),
        reverse=True,
    )
    node["children"] = children
    node.pop("_child_index", None)

    if node["kind"] == "restore_point":
        return node

    node["restore_points_count"] = sum(int(child.get("restore_points_count") or 0) for child in children)
    node["last_restore_point_at"] = next(
        (child.get("last_restore_point_at") for child in children if child.get("last_restore_point_at")),
        None,
    )
    node["health"] = _aggregate_backup_health([str(child.get("health") or "") for child in children])

    candidates = [child.get("_restore_candidate") for child in children if isinstance(child.get("_restore_candidate"), dict)]
    if candidates:
        latest_candidate = max(
            candidates,
            key=lambda candidate: common._sort_key(candidate["point"]),
        )
        node["_restore_candidate"] = latest_candidate
        node["latest_restore_point"] = latest_candidate["summary"]
    else:
        node["_restore_candidate"] = None
        node["latest_restore_point"] = None

    if node["kind"] in {"backup_chain", "protected_object"}:
        candidate = node.get("_restore_candidate")
        if isinstance(candidate, dict):
            node["can_restore"] = True
            node["disabled_reason"] = None
            node["restore_payload"] = candidate["payload"]
        else:
            node["can_restore"] = False
            node["disabled_reason"] = "No valid restore points are available under this node."
            node["restore_payload"] = None
    else:
        node["can_restore"] = False
        node["disabled_reason"] = _restore_disabled_reason_for_kind(str(node.get("kind") or ""))
        node["restore_payload"] = None

    if node["kind"] in {"backup_chain", "protected_object"} and children:
        point_types = {str(child.get("backup_type") or "") for child in children if child.get("backup_type")}
        node["backup_type"] = "incremental" if "incremental" in point_types else "full" if point_types else None
    else:
        node["backup_type"] = None

    return node


def _strip_backup_tree_internal_keys(node: dict[str, Any]) -> dict[str, Any]:
    node.pop("_child_index", None)
    node.pop("_restore_candidate", None)
    node["children"] = [_strip_backup_tree_internal_keys(child) for child in node.get("children", [])]
    return node


def list_backup_tree() -> list[dict[str, Any]]:
    root = {"children": [], "_child_index": {}}
    for chain in list_backup_chains():
        restore_points = [
            point_records.normalize_backup_point(point)
            for point in chain.get("restore_points", [])
            if isinstance(point, dict)
        ]
        if not restore_points:
            continue

        restore_points.sort(key=common._sort_key, reverse=True)
        latest_point = restore_points[0]
        repository_id = str(chain.get("repository", {}).get("id") or chain.get("repository_id") or latest_point.get("repository_id") or "") or None
        repository_name = str(chain.get("repository", {}).get("name") or chain.get("repository_name") or latest_point.get("repository_name") or "") or None
        inventory_id = str(chain.get("inventory", {}).get("id") or chain.get("inventory_id") or latest_point.get("inventory_id") or "") or None
        inventory_name = str(chain.get("inventory", {}).get("name") or chain.get("inventory_name") or latest_point.get("inventory_name") or "") or None
        job_id = str(chain.get("job", {}).get("id") or chain.get("job_id") or latest_point.get("job_id") or "") or None
        job_name = str(chain.get("job", {}).get("name") or chain.get("job_name") or latest_point.get("job_name") or "") or None
        protected_object_id = str(chain.get("vm", {}).get("id") or chain.get("vm_id") or latest_point.get("vm_id") or "") or None
        protected_object_name = str(chain.get("vm", {}).get("name") or chain.get("vm_name") or latest_point.get("vm_name") or "") or None
        backup_id = str(chain.get("id") or latest_point.get("chain_id") or "")
        backup_name = str(chain.get("name") or "")
        backup_type = "incremental" if any(point_records._restore_point_type(point) == "incremental" for point in restore_points) else "full"

        repository_label = repository_name or repository_id or "Unassigned Repository"
        inventory_label = inventory_name or inventory_id or "Unassigned Inventory"
        job_label = job_name or job_id or "Unknown Job"
        protected_object_label = protected_object_name or protected_object_id or "Unknown Protected Object"
        chain_label = "Incremental chain" if backup_type == "incremental" else "Full chain" if backup_type == "full" else "Backup chain"

        repository_node = _ensure_backup_tree_child(
            root,
            f"repository::{repository_id or repository_name or backup_id}",
            lambda: _new_backup_tree_node(
                node_id=f"repository::{repository_id or repository_name or backup_id}",
                kind="repository",
                label=repository_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
            ),
        )
        inventory_node = _ensure_backup_tree_child(
            repository_node,
            f"inventory::{repository_id or repository_label}::{inventory_id or inventory_name or backup_id}",
            lambda: _new_backup_tree_node(
                node_id=f"inventory::{repository_id or repository_label}::{inventory_id or inventory_name or backup_id}",
                kind="inventory",
                label=inventory_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
                inventory_id=inventory_id,
                inventory_name=inventory_name or inventory_label,
            ),
        )
        job_node = _ensure_backup_tree_child(
            inventory_node,
            f"job::{repository_id or repository_label}::{inventory_id or inventory_label}::{job_id or job_name or backup_id}",
            lambda: _new_backup_tree_node(
                node_id=f"job::{repository_id or repository_label}::{inventory_id or inventory_label}::{job_id or job_name or backup_id}",
                kind="job",
                label=job_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
                inventory_id=inventory_id,
                inventory_name=inventory_name or inventory_label,
                job_id=job_id,
                job_name=job_name or job_label,
            ),
        )
        protected_object_node = _ensure_backup_tree_child(
            job_node,
            f"protected_object::{repository_id or repository_label}::{inventory_id or inventory_label}::{job_id or job_label}::{protected_object_id or protected_object_name or backup_id}",
            lambda: _new_backup_tree_node(
                node_id=f"protected_object::{repository_id or repository_label}::{inventory_id or inventory_label}::{job_id or job_label}::{protected_object_id or protected_object_name or backup_id}",
                kind="protected_object",
                label=protected_object_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
                inventory_id=inventory_id,
                inventory_name=inventory_name or inventory_label,
                job_id=job_id,
                job_name=job_name or job_label,
                protected_object_id=protected_object_id,
                protected_object_name=protected_object_name or protected_object_label,
            ),
        )
        chain_node = _ensure_backup_tree_child(
            protected_object_node,
            f"backup_chain::{backup_id}",
            lambda: _new_backup_tree_node(
                node_id=f"backup_chain::{backup_id}",
                kind="backup_chain",
                label=chain_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
                inventory_id=inventory_id,
                inventory_name=inventory_name or inventory_label,
                job_id=job_id,
                job_name=job_name or job_label,
                protected_object_id=protected_object_id,
                protected_object_name=protected_object_name or protected_object_label,
                backup_id=backup_id,
                backup_name=backup_name or chain_label,
            ),
        )

        chain_node["children"] = []
        chain_node["_child_index"] = {}
        for point in restore_points:
            point_health = _normalize_backup_health(point.get("status"))
            restore_candidate = _restore_candidate_from_point(point)
            point_label = str(point.get("created_at") or point.get("id") or "Restore point")
            point_node = _new_backup_tree_node(
                node_id=f"restore_point::{point.get('id')}",
                kind="restore_point",
                label=point_label,
                repository_id=repository_id,
                repository_name=repository_name or repository_label,
                inventory_id=inventory_id,
                inventory_name=inventory_name or inventory_label,
                job_id=job_id,
                job_name=job_name or job_label,
                protected_object_id=protected_object_id,
                protected_object_name=protected_object_name or protected_object_label,
                backup_id=backup_id,
                backup_name=backup_name or chain_label,
                restore_point_id=str(point.get("id") or ""),
                timestamp=str(point.get("created_at") or "") or None,
                health=point_health,
                backup_type=point_records._restore_point_type(point),
                can_restore=restore_candidate is not None,
                disabled_reason=None if restore_candidate is not None else f"Restore point status is {point.get('status') or 'unavailable'}.",
                restore_payload=restore_candidate["payload"] if restore_candidate is not None else None,
                latest_restore_point=restore_candidate["summary"] if restore_candidate is not None else {
                    "id": point.get("id"),
                    "created_at": point.get("created_at"),
                    "point_type": point_records._restore_point_type(point),
                    "status": point.get("status"),
                    "health": point_health,
                    "available": False,
                },
                restore_points_count=1,
            )
            point_node["_restore_candidate"] = restore_candidate
            chain_node["children"].append(point_node)

    nodes = [_finalize_backup_tree_node(node) for node in root["children"]]
    nodes.sort(
        key=lambda node: (
            str(node.get("last_restore_point_at") or ""),
            str(node.get("label") or "").lower(),
            str(node.get("id") or ""),
        ),
        reverse=True,
    )
    return [_strip_backup_tree_internal_keys(node) for node in nodes]


def get_backup_chain(backup_id: str) -> dict[str, Any]:
    chains = point_records.grouped_backup_points()
    points = chains.get(backup_id)
    if not points:
        raise api_error(404, "backup_not_found", "Backup chain not found", backup_id=backup_id)
    return backup_chain_to_dto(points)
