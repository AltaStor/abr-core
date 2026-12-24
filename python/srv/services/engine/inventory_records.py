# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any

from python.srv.core.mongo_db_wrapper import (
    HYPERVISORS,
    RESOURCES_BY_HV,
    catalog_records,
)
from python.srv.core.storage_tool import mask_credential_fields
from python.srv.core.utils import utc_now
from python.srv.plugins.vcenter import disk_transport
from python.srv.services.engine import common
from python.srv.services.engine.common import MAX_LONG_TEXT_LENGTH, MAX_TEXT_LENGTH
from python.srv.services.inventory_management import (
    inventory_references,
    inventory_type_from_record,
)

INVENTORY_TEXT_FIELDS = (
    ("address", "Inventory address", MAX_TEXT_LENGTH, False),
    ("username", "Inventory username", MAX_TEXT_LENGTH, False, True),
    ("password", "Inventory password", MAX_TEXT_LENGTH, True, True),
    ("token", "Inventory token", MAX_LONG_TEXT_LENGTH, True),
)


def normalize_inventory_record(record: dict[str, Any]) -> dict[str, Any]:
    item = common._json_clone(record)
    item.pop("connection_revision", None)
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    credentials = metadata.get("credentials") if isinstance(metadata.get("credentials"), dict) else {}
    metadata["credentials"] = credentials
    item["metadata"] = metadata
    item["type"] = inventory_type_from_record(item)
    item["status"] = str(item.get("status") or "unknown")
    item["created_at"] = str(item.get("created_at") or utc_now())
    item["updated_at"] = str(item.get("updated_at") or item["created_at"])
    item["last_scan_at"] = item.get("last_scan_at")
    item["status_checked_at"] = item.get("status_checked_at")
    item["status_error"] = item.get("status_error")
    item["discovery"] = {
        "last_scan_at": item.get("last_scan_at"),
        "last_scan_error": item.get("last_scan_error"),
        "vm_count": int(item.get("vm_count") or 0),
        "host_count": int(item.get("host_count") or 0),
        "cluster_count": int(item.get("cluster_count") or 0),
    }
    item["connection"] = {
        "address": item.get("address") or item.get("endpoint"),
        "endpoint": item.get("endpoint") or item.get("address"),
        "port": metadata.get("port"),
        "username": credentials.get("username") or item.get("username"),
        "token_present": bool(metadata.get("token")),
        "insecure": not bool(metadata.get("verify_ssl", True)),
        "protocol": metadata.get("protocol"),
    }
    if item["type"] == "vsphere":
        item.update(disk_transport.inventory_view(item))
    refs = inventory_references(str(item.get("id") or ""))
    referenced_jobs = refs["jobs"] if isinstance(refs.get("jobs"), list) else []
    active_sessions = refs["tasks"] if isinstance(refs.get("tasks"), list) else []
    item["referenced_jobs"] = referenced_jobs
    item["jobs_count"] = len(referenced_jobs)
    item["active_sessions"] = active_sessions
    item["active_session_count"] = len(active_sessions)
    item["can_delete"] = not referenced_jobs and not active_sessions
    item["delete_disabled_reason"] = (
        "Inventory is referenced by backup jobs"
        if referenced_jobs
        else "Inventory has queued or running sessions"
        if active_sessions
        else None
    )
    mask_credential_fields(metadata)
    return item


def list_inventory_records() -> list[dict[str, Any]]:
    items = [normalize_inventory_record(item) for item in catalog_records(HYPERVISORS)]
    items.sort(key=lambda entry: (str(entry.get("name") or "").lower(), str(entry.get("id") or "")))
    return items


def _inventory_record_for_update(record_id: str) -> dict[str, Any]:
    return common.stored_record(HYPERVISORS, record_id, label="Inventory")


def resolve_inventory(
    name: str | None = None,
    record_id: str | None = None,
    *,
    name_option: str = "--name",
    id_option: str = "--id",
) -> dict[str, Any]:
    return normalize_inventory_record(
        common.resolve_selector(
            list_inventory_records(),
            name=name,
            record_id=record_id,
            label="Inventory",
            name_option=name_option,
            id_option=id_option,
        )
    )


def _resolve_inventory_vm_records(inventory_id: str) -> list[dict[str, Any]]:
    items = []
    for resource in RESOURCES_BY_HV.get(inventory_id, {}).values():
        if str(resource.get("resource_type") or "") != "virtual_machine":
            continue
        items.append(resource)
    items.sort(key=lambda item: (str(item.get("name") or "").lower(), str(item.get("external_id") or "")))
    return items


def _inventory_vm_name_exists(inventory_id: str, vm_name: str) -> bool:
    lowered = vm_name.lower()
    return any(str(resource.get("name") or "").lower() == lowered for resource in _resolve_inventory_vm_records(inventory_id))
