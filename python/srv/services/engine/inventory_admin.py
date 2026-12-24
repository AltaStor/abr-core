# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import threading
from typing import Any
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import (
    CATALOG_LOCK,
    HYPERVISORS,
    JOBS,
    RESOURCES_BY_HV,
    TASKS,
    catalog_entries,
    catalog_records,
    delete_hypervisor,
    persist_hypervisor,
    hypervisor_connection_is_current,
    replace_resources_for_hypervisor,
    update_hypervisor_fields,
    update_hypervisor_unless_reconnected,
    update_job,
)
from python.srv.core.utils import utc_now
from python.srv.plugins.hyperv.hyperv import (
    WINRM_PORTS,
    log_detected_protocol,
    with_protocol,
)
from python.srv.plugins.pve import inventory as pve_inventory
from python.srv.plugins.vcenter import disk_transport
from python.srv.plugins.vcenter.host_cluster import (
    EsxHostClusterUnknownError,
    EsxHostInClusterError,
    bypass_warning,
)
from python.srv.services import catalog_events, vsphere_access
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.engine import (
    common,
    inventory_records,
    job_records,
    replication_settings,
    session_records,
)
from python.srv.services.engine.inventory_records import INVENTORY_TEXT_FIELDS
from python.srv.services.inventory_management import (
    INVENTORY_KIND_BY_TYPE,
    HyperVAlreadyRegisteredError,
    InventoryProviderRegistry,
    InventoryUnreachableError,
    apply_inventory_updates,
    assert_hyperv_identity_is_new,
    assert_inventory_registrable,
    connection_fields_changed,
    creatable_inventory_types,
    default_port_for_type,
    extract_host,
    inventory_protocol,
    inventory_references,
    inventory_type_from_record,
    normalize_inventory_type,
)

LOGGER = logging.getLogger(__name__)

# Whether `inventory add` kicks off VM discovery in the background. Off by
# default so engine-level tests stay deterministic; the running server enables
# it during startup (see backup_server lifespan). Discovery is best-effort —
# failures are logged, and the lazy discovery inside `job create` remains as the
# safety net if the background scan has not finished or failed.
AUTO_DISCOVER_ON_INVENTORY_ADD = False

# One lock per inventory so a background add-time scan and a lazy job-create
# scan never run concurrently for the same inventory (no duplicate discovery).
_INVENTORY_DISCOVERY_REGISTRY_LOCK = threading.Lock()
_INVENTORY_DISCOVERY_LOCKS: dict[str, threading.Lock] = {}

VM_REASSIGNMENTS_KEPT = 10


def _inventory_discovery_lock(inventory_id: str) -> threading.Lock:
    with _INVENTORY_DISCOVERY_REGISTRY_LOCK:
        lock = _INVENTORY_DISCOVERY_LOCKS.get(inventory_id)
        if lock is None:
            lock = threading.Lock()
            _INVENTORY_DISCOVERY_LOCKS[inventory_id] = lock
        return lock


def discover_inventory_vms(inventory_id: str, *, force: bool = False) -> list[dict[str, Any]]:
    """Discover and persist an inventory's resources, idempotently.

    Serialised per-inventory: if another caller (e.g. a background add-time
    scan) already populated VMs while we waited for the lock, we skip the
    rescan instead of running it twice. Propagates ``rescan_inventory``'s
    ``502 inventory_rescan_failed`` if discovery itself fails.
    """
    lock = _inventory_discovery_lock(inventory_id)
    with lock:
        if not force and inventory_records._resolve_inventory_vm_records(inventory_id):
            return inventory_records._resolve_inventory_vm_records(inventory_id)
        rescan_inventory(inventory_id)
        return inventory_records._resolve_inventory_vm_records(inventory_id)


def schedule_inventory_discovery(inventory_id: str, *, force: bool = False) -> threading.Thread:
    """Run discovery for an inventory in a background daemon thread.

    Best-effort: keeps `inventory add` responsive and never lets a discovery
    failure escape. Returns the thread so callers/tests can join if needed.
    ``force`` bypasses discover_inventory_vms's "already has VMs, skip"
    shortcut -- needed by callers (e.g. a completed in-place restore) that
    know the inventory is stale and must actually rescan, not just ensure
    *some* discovery has run at some point.
    """

    def _run() -> None:
        try:
            discover_inventory_vms(inventory_id, force=force)
        except Exception as exc:
            reason = (exc.details.get("error") or exc.message) if isinstance(exc, ApiError) else exc
            LOGGER.warning("Background inventory discovery of inventory %s did not finish: %s", inventory_id, reason)
            LOGGER.debug("Inventory discovery failure detail", exc_info=True)

    thread = threading.Thread(
        target=_run,
        name=f"inventory-discovery-{inventory_id}",
        daemon=True,
    )
    thread.start()
    return thread


def _inventory_endpoint_key(record: dict[str, Any]) -> tuple[str, int]:
    """(host, port) of the box a record points at, for duplicate detection.

    The host is re-derived from `address` rather than read from
    `metadata["host"]` so that records written by either inventory-create path
    compare equal regardless of how each normalized the address.
    """
    metadata = record.get("metadata")
    raw_port = metadata.get("port") if isinstance(metadata, dict) else None
    try:
        port = int(raw_port or 0)
    except (TypeError, ValueError):
        port = 0
    host = extract_host(str(record.get("address") or record.get("endpoint") or ""))
    return host.strip().lower(), port


def _inventory_api_or_422(inventory_type: str, payload: dict[str, Any]) -> str | None:
    """A hypervisor's own API from ``api`` (or ABR-495's ``transport``), or None for inherit and an empty value."""
    given = {field: payload[field] for field in ("api", "transport") if payload.get(field) is not None}
    parsed: dict[str, str | None] = {}
    for field, value in given.items():
        try:
            parsed[field] = disk_transport.parse_api(value, field=field, inherit_allowed=True)
        except ValueError as exc:
            raise api_error(422, "invalid_inventory", f"Inventory {exc}", fields={field: str(exc)}) from exc
    common._ensure(
        len(set(parsed.values())) <= 1,
        422,
        "invalid_inventory",
        "api and transport name the same setting; give one of them, or the same value in both",
    )
    api = next(iter(parsed.values()), None)
    if api is not None:
        common._ensure(
            inventory_type == "vsphere",
            422,
            "invalid_inventory",
            f"{next(iter(parsed))} applies to vSphere inventories (vCenter or ESXi) only",
        )
    return api


def _inventory_library_or_422(inventory_type: str, value: Any) -> str | None:
    """An inventory's own VDDK library, checked on this server, or None for inherit and an empty value."""
    text = str(value or "").strip()
    if text in ("", disk_transport.INHERIT):
        return None
    common._ensure(
        inventory_type == "vsphere",
        422,
        "invalid_inventory",
        "vddk_library applies to vSphere inventories (vCenter or ESXi) only",
    )
    return vsphere_access.vddk_library_or_error(text)


def _apply_inventory_access(record: dict[str, Any], payload: dict[str, Any], *, creating: bool) -> bool:
    """Set a hypervisor's own API and VDDK library from the request; True when anything was asked for.

    ``api`` and ABR-495's ``transport`` are the same setting. The API the hypervisor ends up with must be one this
    server can use, and a VDDK library needs the VDDK.
    """
    asked = [
        key
        for key in ("api", "transport", "vddk_library")
        if key in payload and (payload[key] is not None or creating)
    ]
    if not asked:
        return False
    inventory_type = inventory_type_from_record(record)
    metadata = dict(record.get("metadata") if isinstance(record.get("metadata"), dict) else {})
    api_asked = "api" in asked or "transport" in asked
    if api_asked:
        api = _inventory_api_or_422(inventory_type, payload)
        if api:
            metadata["vsphere_transport"] = api
        else:
            metadata.pop("vsphere_transport", None)
    if "vddk_library" in asked:
        library = _inventory_library_or_422(inventory_type, payload["vddk_library"])
        if library:
            metadata["vddk_library"] = library
        else:
            metadata.pop("vddk_library", None)
    record["metadata"] = metadata
    if inventory_type != "vsphere":
        return True
    access = disk_transport.resolve_access(record)
    if "vddk_library" in asked and metadata.get("vddk_library") and access["api"] != disk_transport.VDDK:
        message = (
            "A VDDK library applies when the hypervisor uses the VDDK, and this one uses the vSphere SOAP API "
            f"({disk_transport.SOURCE_NAMES[access['api_source']]})"
        )
        raise api_error(422, "invalid_vddk_library", message, fields={"vddk_library": message})
    if api_asked and metadata.get("vsphere_transport"):
        api = access["api"]
        library = disk_transport.explicit_library(access["vddk_library"], access["vddk_library_source"])
        problem = disk_transport.transport_problem(api, library=library)
        common._ensure(problem is None, 503, "transport_unavailable", str(problem), transport=api, fields={"api": str(problem)})
    return True


def create_inventory_record(payload: dict[str, Any]) -> dict[str, Any]:
    requested_type = str(payload.get("type") or "").strip()
    supported_types = ", ".join(creatable_inventory_types())
    common._ensure(
        bool(requested_type),
        422,
        "invalid_inventory",
        f"Inventory type is required. Supported types: {supported_types}",
    )
    common._ensure(
        requested_type.lower() in creatable_inventory_types(),
        422,
        "invalid_inventory",
        f"Unsupported inventory type: {requested_type}. Supported types: {supported_types}",
        type=requested_type,
    )
    inventory_type = normalize_inventory_type(requested_type)
    name = str(payload.get("name") or "")
    address = str(payload.get("address") or "").strip()
    port = int(payload.get("port") or 0) if payload.get("port") is not None else None
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    token = str(payload.get("token") or "").strip()
    insecure = bool(payload.get("insecure", False))
    description = str(payload.get("description") or "")
    try:
        protocol = inventory_protocol(inventory_type, payload.get("protocol"))
    except ValueError as exc:
        raise api_error(422, "invalid_inventory", str(exc)) from exc
    common._ensure(bool(name.strip()), 422, "invalid_inventory", "Inventory name is required")
    common._ensure_ascii_name(name, field="Inventory name", code="invalid_inventory")
    common._validate_text_fields(payload, INVENTORY_TEXT_FIELDS, code="invalid_inventory")
    common._ensure_description_text(common._description_value(payload), field="Inventory description", code="invalid_inventory")
    common._ensure(bool(address), 422, "invalid_inventory", "Inventory address is required")
    bypass_vcenter = bool(payload.get("bypass_vcenter"))
    common._ensure(
        not bypass_vcenter or inventory_type == "vsphere",
        422,
        "invalid_inventory",
        "--bypass-vcenter (bypass_vcenter in the API) is for an ESXi host whose vCenter is down; it takes a vSphere "
        "inventory only",
    )
    if inventory_type == "vsphere":
        common._ensure(bool(username), 422, "invalid_inventory", "vSphere inventory requires username")
        common._ensure(bool(password), 422, "invalid_inventory", "vSphere inventory requires password")
    elif inventory_type == "proxmox-ve":
        try:
            pve_inventory.check_root_user(username)
        except ValueError as exc:
            raise api_error(422, "invalid_inventory", str(exc)) from exc
        common._ensure(bool(password), 422, "invalid_inventory", "Proxmox VE inventory requires root's password")
        common._ensure(not token, 422, "invalid_inventory", "Proxmox VE inventory takes no token: AltaStor creates its own")
    else:
        common._ensure(bool(token or (username and password)), 422, "invalid_inventory", "Inventory requires either token or username/password")
    created_at = utc_now()
    if port is not None:
        effective_port = port
    elif protocol:
        effective_port = WINRM_PORTS[protocol]
    else:
        effective_port = default_port_for_type(inventory_type)
    # Reject both a reused name and a second registration of the same box: the
    # same host under two names yields duplicate snapshots and duplicate jobs
    # racing each other on one vCenter.
    endpoint_key = (extract_host(address).strip().lower(), effective_port)
    for existing in catalog_records(HYPERVISORS):
        if str(existing.get("name") or "").lower() == name.lower():
            raise api_error(409, "inventory_name_exists", "Inventory name already exists", name=name)
        if endpoint_key[0] and _inventory_endpoint_key(existing) == endpoint_key:
            existing_name = str(existing.get("name") or "")
            raise api_error(
                409,
                "inventory_address_exists",
                f"This host is already registered as inventory '{existing_name}'",
                address=address,
                port=effective_port,
                existing_id=str(existing.get("id") or ""),
                existing_name=existing_name,
            )
    record = {
        "id": str(uuid4()),
        "name": name,
        "type": inventory_type,
        "kind": INVENTORY_KIND_BY_TYPE[inventory_type],
        "address": address,
        "endpoint": address,
        "username": username or None,
        "status": "unknown",
        "description": description,
        "created_at": created_at,
        "updated_at": created_at,
        "last_scan_at": None,
        "status_checked_at": None,
        "status_error": None,
        "vm_count": 0,
        "host_count": 0,
        "cluster_count": 0,
        "metadata": {
            "host": address.split("/", 1)[0].split(":", 1)[0],
            "port": effective_port,
            "port_explicit": port is not None,
            **({"protocol": protocol} if protocol else {}),
            "verify_ssl": not insecure,
            "credentials": {
                "username": username or None,
                "password": password or None,
            },
            "token": token or None,
            **({"bypass_vcenter": True} if bypass_vcenter else {}),
        },
    }
    _apply_inventory_access(record, payload, creating=True)
    try:
        proof = _proof_of_connection(assert_inventory_registrable(record))
    except EsxHostInClusterError as exc:
        raise api_error(
            409,
            exc.code,
            str(exc),
            **exc.details,
        ) from exc
    except InventoryUnreachableError as exc:
        raise _refused_access(exc, str(exc), address, record.get("metadata"), effective_port) from exc
    except pve_inventory.PveAlreadyRegisteredError as exc:
        raise _already_registered_error(exc) from exc
    record = pve_inventory.apply_setup(record, proof)
    warnings = _bypassed_vcenter(record, str(proof.get("managed_by") or ""))
    try:
        record = _apply_inventory_identity(record, proof.get("identity") or {})
    except HyperVAlreadyRegisteredError as exc:
        raise _already_registered_error(exc) from exc
    if proof:
        checked_at = utc_now()
        record["status"] = "available"
        record["status_checked_at"] = checked_at
        record["status_error"] = None
        record["updated_at"] = checked_at
    persist_hypervisor(record)
    RESOURCES_BY_HV.setdefault(record["id"], {})
    if AUTO_DISCOVER_ON_INVENTORY_ADD:
        # Kick off discovery now so VM names are usable quickly, but keep `add`
        # responsive by doing it in the background. Lazy discovery in
        # `job create` still covers the case where this has not finished.
        schedule_inventory_discovery(record["id"])
    created = inventory_records.normalize_inventory_record(record)
    return {**created, "warnings": warnings} if warnings else created


def _bypassed_vcenter(record: dict[str, Any], managed_by: str) -> list[str]:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    if not managed_by:
        metadata.pop("bypass_vcenter", None)
        return []
    metadata["managed_by_vcenter"] = managed_by
    warning = bypass_warning(managed_by)
    LOGGER.warning("Inventory %s: %s", record.get("name"), warning)
    return [warning]


def _proof_of_connection(result: Any) -> dict[str, Any]:
    return result if isinstance(result, dict) else {}


def _already_registered_error(exc: HyperVAlreadyRegisteredError | pve_inventory.PveAlreadyRegisteredError) -> ApiError:
    return api_error(
        409,
        "inventory_already_registered",
        str(exc),
        scope=exc.scope,
        subject=exc.subject,
        existing_id=exc.existing_id,
        existing_name=exc.existing_name,
    )


def _record_inventory_identity(record: dict[str, Any], identity: Any) -> dict[str, Any]:
    if not isinstance(identity, dict) or not identity:
        return record
    updated = dict(record)
    metadata = dict(updated.get("metadata") if isinstance(updated.get("metadata"), dict) else {})
    metadata["cluster_name"] = str(identity.get("cluster") or "") or None
    metadata["computer_name"] = str(identity.get("computer") or "") or None
    protocol = str(identity.get("protocol") or "")
    if protocol and not metadata.get("protocol"):
        metadata = with_protocol(metadata, protocol)
        log_detected_protocol(str(updated.get("name") or updated.get("id") or ""), protocol)
    updated["metadata"] = metadata
    return updated


def _apply_inventory_identity(record: dict[str, Any], identity: Any) -> dict[str, Any]:
    if not isinstance(identity, dict) or not identity:
        return record
    assert_hyperv_identity_is_new(record, identity)
    return _record_inventory_identity(record, identity)


def _inventory_left_as_it_was(record: dict[str, Any], exc: InventoryUnreachableError) -> ApiError:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    host = str(metadata.get("host") or "")
    port = int(metadata.get("port", 443) or 443)
    message = (
        f"The TLS certificate of {host}:{port} is not trusted by this appliance, so certificate verification is not "
        f"turned on, and inventory {record.get('name')} is left as it was. Keep it --insecure, or give {host} a "
        "certificate this appliance trusts"
        if inventory_type_from_record(record) == "vsphere"
        else f"{exc}. Inventory {record.get('name')} is left as it was"
    )
    return _refused_access(exc, message, host, metadata, port)


def _saved_with_the_new_token(record: dict[str, Any], exc: InventoryUnreachableError, checked_at: str) -> ApiError:
    """Saves the inventory with the API token of a setup again whose check failed, since the old token is gone."""
    proof = exc.proof or {}
    saved = _apply_inventory_identity(pve_inventory.apply_setup(record, proof), proof.get("identity"))
    saved.update(status="unavailable", status_error=str(exc), status_checked_at=checked_at, updated_at=checked_at)
    persist_hypervisor({**saved, "connection_revision": uuid4().hex})
    metadata = saved["metadata"]
    message = (
        f"{exc}. The cluster is set up again, and inventory {record.get('name')} is saved with the new API token and "
        "shown as unavailable. Once the cause is fixed, abr inventory test shows it as available again"
    )
    return _refused_access(exc, message, str(metadata.get("host") or ""), metadata, int(metadata.get("port") or 443))


def _refused_access(
    exc: InventoryUnreachableError, message: str, address: str, metadata: Any, api_port: int
) -> ApiError:
    """422 inventory_unreachable with the service and port that failed; a setup that reached the cluster and failed on
    a node, such as a package apt could not install, is inventory_setup_failed and names the node and the cause
    instead, so that no one checks the network or port 22 for it."""
    if exc.reached:
        found = {"node": exc.node, "failure": exc.failure, "apt": exc.apt}
        return api_error(
            422,
            "inventory_setup_failed",
            message,
            address=address,
            reason=exc.reason,
            **{key: value for key, value in found.items() if value},
        )
    return api_error(
        422,
        "inventory_unreachable",
        message,
        address=address,
        reason=exc.reason,
        **_failed_access(exc, metadata, api_port),
    )


def _failed_access(exc: InventoryUnreachableError, metadata: Any, api_port: int) -> dict[str, Any]:
    if exc.service != "ssh":
        found: dict[str, Any] = {"port": exc.port or api_port, **({"service": exc.service} if exc.service else {})}
    else:
        pve = (metadata or {}).get("pve") if isinstance(metadata, dict) else None
        found = {"port": exc.port or int((pve or {}).get("ssh_port") or 22), "service": "ssh"}
    ports = exc.ports or ([(found["service"], found["port"])] if exc.reason == "unreachable" and found.get("service") else [])
    if ports:
        found["unreachable"] = [{"service": service, "port": port} for service, port in ports]
    return found


def _recheck_inventory_connection(record: dict[str, Any], *, refuse_untrusted_certificate: bool = False) -> dict[str, Any]:
    updated = dict(record)
    checked_at = utc_now()
    sets_up = inventory_type_from_record(updated) == "proxmox-ve" and bool(pve_inventory.root_password(updated))
    try:
        proof = _proof_of_connection(assert_inventory_registrable(updated))
    except EsxHostClusterUnknownError as exc:
        LOGGER.warning("Inventory %s after an edit: %s", record.get("id"), exc)
        proof = {"identity": {}}
    except (EsxHostInClusterError, InventoryUnreachableError) as exc:
        if sets_up and isinstance(exc, InventoryUnreachableError):
            if exc.proof:
                raise _saved_with_the_new_token(updated, exc, checked_at) from exc
            raise _inventory_left_as_it_was(updated, exc) from exc
        if refuse_untrusted_certificate and getattr(exc, "reason", None) == "certificate":
            raise _inventory_left_as_it_was(updated, exc) from exc
        updated["status"] = "unavailable"
        updated["status_error"] = str(exc)
        updated["status_checked_at"] = checked_at
        updated["updated_at"] = checked_at
        return updated
    except pve_inventory.PveAlreadyRegisteredError:
        raise
    except Exception as exc:
        if sets_up:
            raise
        LOGGER.warning(
            "Could not re-check inventory %s after an edit: %s", record.get("id"), exc
        )
        updated["status"] = "unavailable"
        updated["status_error"] = str(exc)
        updated["status_checked_at"] = checked_at
        updated["updated_at"] = checked_at
        return updated
    if not proof:
        return updated
    updated = pve_inventory.apply_setup(updated, proof)
    updated = _apply_inventory_identity(updated, proof.get("identity") or {})
    updated["status"] = "available"
    updated["status_error"] = None
    updated["status_checked_at"] = checked_at
    updated["updated_at"] = checked_at
    return updated


def edit_inventory_record(record_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    record = inventory_records._inventory_record_for_update(record_id)
    common._validate_text_fields(payload, INVENTORY_TEXT_FIELDS, code="invalid_inventory")
    common._ensure_description_text(common._description_value(payload), field="Inventory description", code="invalid_inventory")
    normalized = dict(record)
    updates: dict[str, Any] = {}
    for field_name in ("name", "address", "port", "protocol", "username", "password", "description"):
        if field_name in payload and payload[field_name] is not None:
            updates[field_name] = payload[field_name]
    if "insecure" in payload and payload["insecure"] is not None:
        metadata = dict(normalized.get("metadata") if isinstance(normalized.get("metadata"), dict) else {})
        metadata["verify_ssl"] = not bool(payload["insecure"])
        normalized["metadata"] = metadata
        normalized["updated_at"] = utc_now()
    if _apply_inventory_access(normalized, payload, creating=False):
        normalized["updated_at"] = utc_now()
    if "token" in payload and payload["token"] is not None:
        metadata = dict(normalized.get("metadata") if isinstance(normalized.get("metadata"), dict) else {})
        metadata["token"] = str(payload["token"] or "") or None
        normalized["metadata"] = metadata
        normalized["updated_at"] = utc_now()
    if updates:
        if "name" in updates:
            new_name = str(updates["name"] or "")
            common._ensure(bool(new_name.strip()), 422, "invalid_inventory", "Inventory name must not be empty")
            common._ensure_ascii_name(new_name, field="Inventory name", code="invalid_inventory")
        normalized = apply_inventory_updates(normalized, updates)
    common._ensure(any(key in payload for key in ("name", "address", "port", "protocol", "username", "password", "description", "token", "insecure", "api", "transport", "vddk_library")), 422, "invalid_inventory", "inventory edit requires at least one editable option")
    if connection_fields_changed(payload):
        verifies = bool((normalized.get("metadata") or {}).get("verify_ssl", True))
        endpoint_or_tls_changed = payload.get("insecure") is False or any(
            payload.get(field) is not None for field in ("address", "port", "protocol")
        )
        try:
            normalized = _recheck_inventory_connection(normalized, refuse_untrusted_certificate=verifies and endpoint_or_tls_changed)
        except (HyperVAlreadyRegisteredError, pve_inventory.PveAlreadyRegisteredError) as exc:
            raise _already_registered_error(exc) from exc
        if _connection_settings(normalized) != _connection_settings(record):
            normalized["connection_revision"] = uuid4().hex
    persist_hypervisor(normalized)
    return inventory_records.normalize_inventory_record(normalized)


def test_inventory(record_id: str) -> dict[str, Any]:
    record = dict(inventory_records._inventory_record_for_update(record_id))
    provider = InventoryProviderRegistry.resolve(record)
    checked_at = utc_now()
    try:
        identity = provider.test_connection(record)
        managed_by = str(identity.pop("managed_by", "") or "") if isinstance(identity, dict) else ""
    except EsxHostInClusterError as exc:
        if not isinstance(exc, EsxHostClusterUnknownError):
            update_hypervisor_unless_reconnected(
                record,
                {
                    "status": "unavailable",
                    "status_error": str(exc),
                    "status_checked_at": checked_at,
                    "updated_at": checked_at,
                },
            )
        return {
            "id": record["id"],
            "name": record.get("name"),
            "type": inventory_type_from_record(record),
            "status": "error",
            "code": exc.code,
            "message": str(exc),
            **exc.details,
            "error": str(exc),
        }
    except Exception as exc:
        update_hypervisor_unless_reconnected(
            record,
            {
                "status": "unavailable",
                "status_error": str(exc),
                "status_checked_at": checked_at,
                "updated_at": checked_at,
            },
        )
        return {
            "id": record["id"],
            "name": record.get("name"),
            "type": inventory_type_from_record(record),
            "status": "error",
            "message": "Unable to connect to virtualization environment",
            "error": str(exc),
        }
    learned = _record_inventory_identity(record, identity)
    update_hypervisor_unless_reconnected(
        record,
        {
            "status": "available",
            "status_error": None,
            "status_checked_at": checked_at,
            "updated_at": checked_at,
            "metadata": learned.get("metadata", record.get("metadata")),
        },
    )
    return {
        "id": record["id"],
        "name": record.get("name"),
        "type": inventory_type_from_record(record),
        "status": "success",
        "message": "Connection successful",
        **({"warnings": [bypass_warning(managed_by)]} if managed_by else {}),
    }


def _vm_reassignment_message(entry: dict[str, Any]) -> str:
    return (
        f"Inventory rescan at {entry.get('reassigned_at')} moved this job from VM {entry.get('previous_vm_id')}, "
        f"which is no longer in the inventory, to VM {entry.get('vm_id')}, which now carries its name "
        f"'{entry.get('vm_name')}'. The job backs up that VM from now on, starting with a full backup"
    )


def _reconcile_jobs_after_vm_identity_change(
    inventory_id: str,
    previous_vm_names: dict[str, str],
    discovered_items: list[dict[str, Any]],
) -> None:
    """Move the jobs of a VM that is gone to the VM that took its name since the last scan, as after a restore.

    A VM that had the name before is another VM and not its successor, so a job never goes over to it.
    previous_vm_names holds the names of the last scan by VM ID."""
    present = {
        str(entry.get("external_id") or ""): str(entry.get("name") or "")
        for entry in discovered_items
        if str(entry.get("resource_type") or "") == "virtual_machine"
    }
    gone: dict[str, list[str]] = {}
    for vm_id, name in previous_vm_names.items():
        if vm_id and name and vm_id not in present:
            gone.setdefault(name, []).append(vm_id)
    replaced: dict[str, tuple[str, str]] = {}
    for name, old_ids in gone.items():
        successors = [vm_id for vm_id, now in present.items() if vm_id and now == name and previous_vm_names.get(vm_id) != name]
        if len(old_ids) == len(successors) == 1:
            replaced[old_ids[0]] = (successors[0], name)
    if not replaced:
        return
    reassigned_at = utc_now()

    def moved(job: dict[str, Any]) -> dict[str, Any] | None:
        vm_ids = job.get("vm_ids")
        if not isinstance(vm_ids, list):
            return None
        entries = [
            {"vm_name": replaced[str(vm_id)][1], "previous_vm_id": str(vm_id), "vm_id": replaced[str(vm_id)][0], "reassigned_at": reassigned_at}
            for vm_id in vm_ids
            if str(vm_id) in replaced
        ]
        if not entries:
            return None
        for entry in entries:
            LOGGER.warning("Job %r: %s", job.get("name") or job.get("id"), _vm_reassignment_message(entry))
        kept = [entry for entry in job.get("vm_reassignments") or [] if isinstance(entry, dict)]
        return job_records.normalize_job_record(
            {
                **job,
                "vm_ids": [replaced[str(vm_id)][0] if str(vm_id) in replaced else vm_id for vm_id in vm_ids],
                "vm_reassignments": [*kept, *entries][-VM_REASSIGNMENTS_KEPT:],
                "updated_at": utc_now(),
            }
        )

    for job_id, job in catalog_entries(JOBS):
        if str(job.get("inventory_id") or job.get("hypervisor_id") or "") != inventory_id:
            continue
        if not replication_settings.is_replication_job(job):
            update_job(job_id, moved)


def _job_vm_reassignments(job: dict[str, Any]) -> list[dict[str, Any]]:
    current = {str(vm_id) for vm_id in job.get("vm_ids") or []}
    return [
        {**entry, "message": _vm_reassignment_message(entry)}
        for entry in job.get("vm_reassignments") or []
        if isinstance(entry, dict) and str(entry.get("vm_id") or "") in current
    ]


def note_vm_reassignment(task: dict[str, Any]) -> dict[str, Any]:
    if str(task.get("task_type") or "") != "backup":
        return task
    job_id = str(task.get("job_id") or "")
    if not job_id or job_id not in JOBS:
        return task
    vm_id = str(task.get("resource_external_id") or "")
    entry = next(
        (item for item in reversed(_job_vm_reassignments(JOBS[job_id])) if str(item.get("vm_id") or "") == vm_id),
        None,
    )
    warnings = task.get("warnings") if isinstance(task.get("warnings"), list) else []
    if entry is None or any(isinstance(item, dict) and item.get("code") == "vm_reassigned" for item in warnings):
        return task
    reassigned_at = str(entry.get("reassigned_at") or "")
    created_at = str(task.get("created_at") or "")
    if any(
        str(other.get("task_type") or "") == "backup"
        and str(other.get("job_id") or "") == job_id
        and str(other.get("resource_external_id") or "") == vm_id
        and str(other.get("id") or "") != str(task.get("id") or "")
        and reassigned_at < str(other.get("created_at") or "") < created_at
        for other in catalog_records(TASKS)
    ):
        return task
    task["warnings"] = [
        *warnings,
        {"code": "vm_reassigned", "message": entry["message"], "previous_vm_id": entry.get("previous_vm_id"), "vm_id": vm_id},
    ]
    session_records._append_task_log(task, level="warn", message=entry["message"], component="session")
    LOGGER.warning("Backup session %s of job %s: %s", task.get("id"), job_id, entry["message"])
    session_records.save_claimed_task(task)
    return task


def rescan_inventory(record_id: str) -> dict[str, Any]:
    record = dict(inventory_records._inventory_record_for_update(record_id))
    provider = InventoryProviderRegistry.resolve(record)
    previous_vm_names = {
        str(resource.get("external_id") or ""): str(resource.get("name") or "")
        for resource in RESOURCES_BY_HV.get(record_id, {}).values()
        if resource.get("resource_type") == "virtual_machine" and resource.get("name")
    }
    try:
        resources = provider.rescan(record)
    except Exception as exc:
        # Persisted (not just raised) so the reason survives past this one
        # response -- a later GET (page reload, background auto-discovery
        # retry) still shows *why* the environment is unavailable instead of
        # just that it is. Cleared below on the next successful rescan.
        failed_at = utc_now()
        stored = update_hypervisor_unless_reconnected(
            record,
            {
                "status": "unavailable",
                "last_scan_error": str(exc),
                "status_error": str(exc),
                "status_checked_at": failed_at,
                "updated_at": failed_at,
            },
        )
        if not stored:
            raise _changed_during_rescan(record) from exc
        raise api_error(
            502,
            "inventory_rescan_failed",
            "Unable to query virtualization environment",
            inventory_id=record_id,
            error=str(exc),
        ) from exc
    discovered_at = utc_now()
    items = []
    counts = {"vm_count": 0, "host_count": 0, "cluster_count": 0}
    for resource in resources:
        entry = dict(resource)
        entry["discovered_at"] = discovered_at
        items.append(entry)
        resource_type = str(entry.get("resource_type") or "")
        if resource_type == "virtual_machine":
            counts["vm_count"] += 1
        elif resource_type == "host":
            counts["host_count"] += 1
        elif resource_type == "cluster":
            counts["cluster_count"] += 1
    with CATALOG_LOCK:
        if not hypervisor_connection_is_current(record):
            raise _changed_during_rescan(record)
        replace_resources_for_hypervisor(record_id, items)
        update_hypervisor_fields(
            record_id,
            {
                **counts,
                "status": "available",
                "last_scan_at": discovered_at,
                "updated_at": discovered_at,
                "last_scan_error": None,
                "status_error": None,
                "status_checked_at": discovered_at,
            },
        )
    _reconcile_jobs_after_vm_identity_change(record_id, previous_vm_names, items)
    updated = dict(record)
    updated.update(counts)
    updated["status"] = "available"
    updated["last_scan_at"] = discovered_at
    updated["updated_at"] = discovered_at
    updated["last_scan_error"] = None
    updated["status_error"] = None
    updated["status_checked_at"] = discovered_at
    # A rescan is when the reference points that no job needs any more are looked for, on a Hyper-V inventory.
    catalog_events.protection_changed(record_id)
    return {
        "id": record_id,
        "name": updated.get("name"),
        "status": updated.get("status"),
        "last_scan_at": updated.get("last_scan_at"),
        "discovery": counts,
    }


def _connection_settings(record: dict[str, Any]) -> tuple[Any, ...]:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    credentials = metadata.get("credentials") if isinstance(metadata.get("credentials"), dict) else {}
    pve = metadata.get("pve") if isinstance(metadata.get("pve"), dict) else {}
    return (
        record.get("address"),
        metadata.get("host"),
        metadata.get("port"),
        metadata.get("protocol"),
        metadata.get("verify_ssl", True),
        credentials.get("username"),
        credentials.get("password"),
        metadata.get("token"),
        pve.get("ssh_key"),
    )


def _changed_during_rescan(record: dict[str, Any]) -> ApiError:
    current = common.stored_record(HYPERVISORS, str(record.get("id") or ""), label="Inventory")
    return api_error(
        409,
        "inventory_changed_during_rescan",
        f"The connection settings of inventory {record.get('name')} were changed while it was rescanned, so what the "
        f"rescan found with the settings before is not kept and the inventory keeps the status the newer check gave it "
        f"({current.get('status') or 'unknown'}). Rescan it again.",
        inventory_id=record.get("id"),
    )


def remove_inventory_record(record_id: str) -> dict[str, Any]:
    inventory = common.stored_record(HYPERVISORS, record_id, label="Inventory")
    refs = inventory_references(record_id)
    if refs["jobs"] or refs["tasks"]:
        raise api_error(
            409,
            "inventory_in_use",
            "Inventory cannot be removed while jobs or active sessions still reference it",
            jobs=refs["jobs"],
            sessions=refs["tasks"],
        )
    # A Proxmox VE cluster keeps the inventory's API token and SSH key until they are taken back.
    warnings = pve_inventory.release(inventory) if inventory_type_from_record(inventory) == "proxmox-ve" else []
    delete_hypervisor(record_id)
    removed = {"id": str(inventory.get("id") or record_id), "removed": True}
    return {**removed, "warnings": warnings} if warnings else removed
