# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any

from python.srv.services.api_errors import api_error
from python.srv.services.engine import common, restore_targets, vm_platforms


def _source_disk_datastore(disk: dict[str, Any]) -> str:
    datastore_name, _folder, _filename = vm_platforms._parse_datastore_path_parts(disk.get("datastore_path"))
    return str(datastore_name or "").strip()


def _collect_restore_mapping(
    mappings: dict[str, str], source: str, target: str, *, flag: str, case_sensitive: bool = False
) -> None:
    def same(left: str, right: str) -> bool:
        return left == right if case_sensitive else left.lower() == right.lower()

    for existing_source, existing_target in mappings.items():
        if not same(existing_source, source):
            continue
        common._ensure(
            same(existing_target, target),
            422,
            "invalid_restore",
            f"{flag} maps the same source twice, to different targets",
            source=existing_source,
            targets=[existing_target, target],
        )
        return
    mappings[source] = target


def _parse_restore_identifier_map(value: Any, *, flag: str, source_key: str, target_key: str) -> dict[str, str]:
    form = f"Each {flag} value must use the form <source>=<target> or <source>:<target>"
    if isinstance(value, dict):
        pairs = list(value.items())
    elif not value:
        return {}
    elif isinstance(value, list):
        pairs = []
        for raw in value:
            if isinstance(raw, dict):
                pairs.append((raw.get(source_key), raw.get(target_key)))
                continue
            text = str(raw or "")
            left, separator, right = text.partition("=")
            if separator != "=":
                left, separator, right = text.partition(":")
            common._ensure(separator in {"=", ":"} and bool(left.strip()) and bool(right.strip()), 422, "invalid_restore", form, value=text)
            pairs.append((left, right))
    else:
        raise api_error(422, "invalid_restore", form)
    mappings: dict[str, str] = {}
    for source, target in pairs:
        source_text = str(source or "").strip()
        target_text = str(target or "").strip()
        common._ensure(bool(source_text) and bool(target_text), 422, "invalid_restore", form)
        _collect_restore_mapping(mappings, source_text, target_text, flag=flag)
    return mappings


def _restore_disk_identities(source_vm: dict[str, Any]) -> list[dict[str, Any]]:
    return [disk for disk in (source_vm.get("disks") or []) if isinstance(disk, dict)]


def _carried_items(items: list[dict[str, Any]]) -> str:
    names = []
    for item in items:
        label, identifier = str(item.get("label") or "").strip(), str(item.get("id") or "").strip()
        names.append(f"{label} ({identifier})" if label and identifier else label or identifier)
    return ", ".join(name for name in names if name) or "none"


def _resolve_restore_disk_placement(
    source_vm: dict[str, Any],
    *,
    inventory_id: str,
    host: dict[str, Any],
    requested: Any,
    restore_mode: str,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    overrides = _parse_restore_identifier_map(
        requested, flag="--disk-datastore", source_key="source_disk", target_key="target_datastore"
    )
    if not overrides:
        return [], {}
    common._ensure(
        restore_mode != "in_place",
        422,
        "invalid_restore",
        "In-place restore keeps every disk on its own datastore and cannot take a disk placement",
    )
    disks = _restore_disk_identities(source_vm)
    position_by_identifier: dict[str, int] = {}
    for position, disk in enumerate(disks, start=1):
        for identifier in (str(disk.get("id") or ""), str(disk.get("label") or "")):
            if identifier:
                position_by_identifier.setdefault(identifier.lower(), position)
    targets: list[dict[str, Any]] = []
    resolved: dict[str, dict[str, Any]] = {}
    for requested_disk, target_identifier in overrides.items():
        position = position_by_identifier.get(requested_disk.lower())
        common._ensure(
            position is not None,
            422,
            "invalid_restore",
            f"Disk placement names a disk this restore point does not carry: {requested_disk} "
            f"(the point carries: {_carried_items(disks)})",
            disk=requested_disk,
            disks=[{"id": disk.get("id"), "label": disk.get("label")} for disk in disks],
        )
        datastore = restore_targets._resolve_restore_target_datastore(inventory_id, target_identifier, host=host)
        target_name = str(datastore.get("name") or "").strip()
        disk = disks[position - 1]
        targets.append(
            {
                "index": position,
                "disk_id": disk.get("id"),
                "label": disk.get("label"),
                "target_datastore": target_name,
            }
        )
        resolved[target_name] = datastore
    return sorted(targets, key=lambda item: int(item["index"])), resolved


def _restore_disk_target_name(
    disk: dict[str, Any],
    position: int,
    disk_targets: dict[int, str],
    placement: dict[str, str],
    default_name: str,
) -> str:
    override = str(disk_targets.get(position) or "").strip()
    if override:
        return override
    return str(placement.get(_source_disk_datastore(disk)) or default_name).strip() or default_name


def _resolve_restore_nic_network_mappings(
    source_vm: dict[str, Any],
    *,
    inventory_id: str,
    host: dict[str, Any] | None,
    requested: Any,
    other_platform: bool = False,
) -> list[dict[str, Any]]:
    overrides = _parse_restore_identifier_map(
        requested, flag="--nic-network", source_key="source_nic", target_key="target_network"
    )
    if not overrides:
        return []
    nics = [nic for nic in (source_vm.get("nics") or []) if isinstance(nic, dict)]
    nic_by_identifier: dict[str, dict[str, Any]] = {}
    for nic in nics:
        for identifier in (str(nic.get("id") or ""), str(nic.get("label") or "")):
            if identifier:
                nic_by_identifier.setdefault(identifier.lower(), nic)
    source_networks = [
        str(nic.get("source_network") or "").strip() for nic in nics if str(nic.get("source_network") or "").strip()
    ]
    mappings: list[dict[str, Any]] = []
    for requested_nic, target_identifier in overrides.items():
        nic = nic_by_identifier.get(requested_nic.lower())
        common._ensure(
            nic is not None,
            422,
            "invalid_restore",
            f"Adapter placement names an adapter this restore point does not carry: {requested_nic} "
            f"(the point carries: {_carried_items(nics)})",
            adapter=requested_nic,
            adapters=[{"id": item.get("id"), "label": item.get("label")} for item in nics],
        )
        network = _resolve_restore_target_network(
            inventory_id, target_identifier, source_networks=[] if other_platform else source_networks, host=host
        )
        mappings.append({"source_nic_id": nic.get("id"), "target_network_id": str(network.get("id") or "")})
    return mappings


def _resolve_adapter_vlans(source_vm: dict[str, Any], conversion: Any) -> dict[int, int | None]:
    """The VLANs a restore to another platform chooses, by the position of the adapter. None is no VLAN."""
    requested = conversion.get("adapter_vlans") if isinstance(conversion, dict) else None
    chosen = _parse_restore_identifier_map(requested, flag="--nic-vlan", source_key="adapter", target_key="vlan")
    nics = [nic for nic in (source_vm.get("nics") or []) if isinstance(nic, dict)]
    positions: dict[str, int] = {}
    for position, nic in enumerate(nics):
        for identifier in (str(nic.get("id") or ""), str(nic.get("label") or "")):
            positions.setdefault(identifier.lower(), position)
    vlans: dict[int, int | None] = {}
    for adapter, value in chosen.items():
        common._ensure(
            adapter.lower() in positions,
            422,
            "invalid_conversion",
            f"adapter_vlans names an adapter this restore point does not carry: {adapter} (the point carries: {_carried_items(nics)})",
            adapter=adapter,
        )
        vlan = None if value.lower() == "none" else int(value) if value.isascii() and value.isdigit() else 0
        common._ensure(
            vlan is None or 1 <= vlan <= 4094, 422, "invalid_conversion", f"The VLAN of {adapter} must be 1 to 4094, or none", value=value
        )
        vlans[positions[adapter.lower()]] = vlan
    return vlans


def _resolve_restore_datastore_placement(
    source_vm: dict[str, Any],
    *,
    inventory_id: str,
    host: dict[str, Any],
    default_datastore: dict[str, Any],
    requested: Any,
    restore_mode: str,
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    disks = [disk for disk in (source_vm.get("disks") or []) if isinstance(disk, dict)]
    source_names: list[str] = []
    for disk in disks:
        name = _source_disk_datastore(disk)
        if name and name not in source_names:
            source_names.append(name)

    default_name = str(default_datastore.get("name") or "").strip()
    placement = {name: default_name for name in source_names}
    resolved = {default_name: default_datastore} if default_name else {}

    overrides = _parse_restore_datastore_map(requested)
    if restore_mode == "in_place":
        common._ensure(
            not overrides,
            422,
            "invalid_restore",
            "In-place restore keeps every disk on its own datastore and cannot take a datastore mapping",
        )
        overrides = {name: name for name in source_names}

    by_lowercase = {name.lower(): name for name in source_names}
    for requested_source, target_identifier in overrides.items():
        source_name = by_lowercase.get(requested_source.lower(), "")
        common._ensure(
            bool(source_name),
            422,
            "invalid_restore",
            "Datastore mapping names a datastore this VM does not use",
            source_datastore=requested_source,
            source_datastores=source_names,
        )
        datastore = restore_targets._resolve_restore_target_datastore(inventory_id, target_identifier, host=host)
        target_name = str(datastore.get("name") or "").strip()
        placement[source_name] = target_name
        resolved[target_name] = datastore

    return placement, resolved


def _resolve_restore_target_network(
    inventory_id: str,
    network_identifier: str,
    *,
    source_networks: list[str],
    host: dict[str, Any] | None = None,
) -> dict[str, Any]:
    identifier = str(network_identifier or "").strip()
    if not identifier:
        raise api_error(422, "invalid_restore", "Target network is required")
    networks = restore_targets._build_restore_target_networks(inventory_id, fallback_names=source_networks)
    host_id = restore_targets._restore_host_identifier(host)
    for network in networks:
        network_id = str(network.get("id") or "")
        network_name = str(network.get("name") or "")
        if identifier == network_id or identifier.lower() == network_name.lower():
            common._ensure(
                restore_targets._restore_network_available_on_host(network, host_id),
                404,
                "network_not_found",
                "Target network is not available on the selected host",
                host=(host or {}).get("name"),
                network=identifier,
            )
            return network
    raise api_error(
        404,
        "network_not_found",
        f"Target network not found in inventory {restore_targets._inventory_label(inventory_id)}: {identifier}",
        inventory_id=inventory_id,
        network=identifier,
    )


def _normalize_restore_mode(value: Any) -> str | None:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    if normalized in {"new_vm", "new-vm", "new"}:
        return "new_vm"
    if normalized in {"in_place", "in-place", "overwrite"}:
        return "in_place"
    raise api_error(
        422,
        "invalid_restore",
        "Restore mode must be one of: new_vm, in_place",
        restore_mode=value,
    )


def _normalize_restore_request_payload(payload: dict[str, Any], point: dict[str, Any]) -> dict[str, Any]:
    target = payload.get("target") if isinstance(payload.get("target"), dict) else {}
    options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    network_mappings = payload.get("network_mappings") if isinstance(payload.get("network_mappings"), list) else []

    restore_mode = _normalize_restore_mode(payload.get("restore_mode"))
    target_inventory_id = str(target.get("inventory_id") or payload.get("target_inventory_id") or "").strip() or None
    target_inventory_name = str(target.get("inventory") or payload.get("target_inventory") or "").strip() or None
    target_host_identifier = str(target.get("host_id") or payload.get("target_host_id") or payload.get("target_host") or "").strip() or None
    target_datastore_identifier = (
        str(target.get("datastore_id") or payload.get("target_datastore_id") or payload.get("target_datastore") or "").strip() or None
    )
    target_vm_name = str(target.get("vm_name") or payload.get("target_vm_name") or payload.get("name") or "").strip() or None
    repository_id = str(payload.get("repository_id") or payload.get("repo_id") or "").strip() or None
    repository_name = str(payload.get("repository") or payload.get("repo") or "").strip() or None
    backup_id = str(payload.get("backup_id") or payload.get("backup") or "").strip() or None
    source_inventory_id = str(payload.get("inventory_id") or "").strip() or None
    force = bool(payload.get("force", False))

    has_explicit_target_block = bool(target)
    has_legacy_target_values = any([target_inventory_id, target_inventory_name, target_host_identifier, target_datastore_identifier, target_vm_name])
    if restore_mode is None:
        restore_mode = "new_vm" if has_explicit_target_block or has_legacy_target_values or not force else "in_place"

    return {
        "restore_point_id": str(payload.get("restore_point_id") or payload.get("point_id") or point.get("id") or "").strip(),
        "backup_id": backup_id,
        "repository_id": repository_id,
        "repository_name": repository_name,
        "source_inventory_id": source_inventory_id,
        "restore_mode": restore_mode,
        "target_inventory_id": target_inventory_id,
        "target_inventory_name": target_inventory_name,
        "target_host_identifier": target_host_identifier,
        "target_datastore_identifier": target_datastore_identifier,
        "target_vm_name": target_vm_name,
        "target_folder_id": str(target.get("folder_id") or "").strip() or None,
        "target_resource_pool_id": str(target.get("resource_pool_id") or "").strip() or None,
        "power_on_after_restore": bool(options.get("power_on_after_restore", payload.get("power_on", payload.get("power_on_after_restore", False)))),
        "preserve_mac_addresses": bool(options.get("preserve_mac_addresses", payload.get("preserve_mac_addresses", False))),
        # A restore to another platform has a default of the server, so no choice and false are two things there.
        "preserve_mac_choice": options.get("preserve_mac_addresses", payload.get("preserve_mac_addresses")),
        "conversion": payload.get("conversion"),
        "preserve_firmware": options.get("preserve_firmware") if "preserve_firmware" in options else payload.get("preserve_firmware"),
        "connect_nics": next((value for value in (options.get("connect_nics"), payload.get("connect_nics")) if value is not None), True) is not False,
        "cluster_role": options.get("cluster_role") if "cluster_role" in options else payload.get("cluster_role"),
        "disk_provisioning": str(options.get("disk_provisioning") or payload.get("disk_provisioning") or payload.get("disk_type") or "").strip() or None,
        "network_mappings": [item for item in network_mappings if isinstance(item, dict)],
        "legacy_network_map": payload.get("network_map"),
        "datastore_map": payload.get("datastore_map") or payload.get("datastore_mappings"),
        "disk_datastore_map": payload.get("disk_datastore_map") or payload.get("disk_datastore_mappings"),
        "nic_network_map": payload.get("nic_network_map") or payload.get("nic_network_mappings"),
        "force": force,
    }


def _validate_restore_request_matches_point(payload: dict[str, Any], point: dict[str, Any]) -> None:
    restore_point_id = str(payload.get("restore_point_id") or "").strip()
    backup_id = str(payload.get("backup_id") or "").strip()
    source_inventory_id = str(payload.get("source_inventory_id") or "").strip()

    if restore_point_id and restore_point_id != str(point.get("id") or ""):
        raise api_error(
            409,
            "restore_point_mismatch",
            "Restore point selector does not match the selected restore point",
            requested_restore_point_id=restore_point_id,
            restore_point_id=point.get("id"),
        )
    if backup_id and backup_id != str(point.get("chain_id") or ""):
        raise api_error(
            409,
            "backup_mismatch",
            "Restore point does not belong to the selected backup chain",
            requested_backup_id=backup_id,
            backup_id=point.get("chain_id"),
        )
    if source_inventory_id and source_inventory_id != str(point.get("inventory_id") or ""):
        raise api_error(
            409,
            "inventory_mismatch",
            "Restore point does not belong to the selected inventory",
            requested_inventory_id=source_inventory_id,
            inventory_id=point.get("inventory_id"),
        )


def _resolve_restore_network_selection(
    *,
    point: dict[str, Any],
    manifest: dict[str, Any],
    target_inventory_id: str,
    mappings: list[dict[str, Any]],
    legacy_network_map: Any,
    host: dict[str, Any] | None = None,
    other_platform: bool = False,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Resolve where the restored VM's network adapters go.

    Returns the source-network-name map every path produces, plus -- for
    per-adapter ``mappings`` -- one entry per mapped adapter, by its position in
    the manifest's ``network_adapters``. The name map alone cannot tell two
    adapters on the same source network apart (a distributed switch's port
    groups used to be recorded under one name, too), so it sent them all to
    whichever target was listed last; the engine applies the per-adapter
    entries first. The names of the source's networks count as networks of the
    target only on the same platform.
    """
    source_vm = restore_targets._build_restore_source_vm(point, manifest)
    source_nics = [item for item in source_vm.get("nics", []) if isinstance(item, dict)]
    if not source_nics:
        return _parse_restore_network_map(legacy_network_map), []

    source_networks = [str(item.get("source_network") or "").strip() for item in source_nics if str(item.get("source_network") or "").strip()]
    # A port group on another host's virtual switch is not a valid destination
    # for this restore, so scope every lookup below to the selected host.
    host_id = restore_targets._restore_host_identifier(host)
    all_networks = restore_targets._build_restore_target_networks(
        target_inventory_id, fallback_names=None if other_platform else source_networks
    )
    target_networks = [item for item in all_networks if restore_targets._restore_network_available_on_host(item, host_id)]
    off_host_ids = {str(item.get("id") or "") for item in all_networks} - {str(item.get("id") or "") for item in target_networks}
    off_host_names = {str(item.get("name") or "") for item in all_networks} - {str(item.get("name") or "") for item in target_networks}
    target_network_ids = {str(item.get("id") or ""): item for item in target_networks}
    target_network_names = {str(item.get("name") or ""): item for item in target_networks}

    legacy = _parse_restore_network_map(legacy_network_map)
    _ensure_restore_network_map_targets(
        legacy,
        source_networks=source_networks,
        target_networks=target_networks,
        off_host_names=off_host_names,
        target_inventory_id=target_inventory_id,
        host=host,
    )

    if mappings:
        resolved: dict[str, str] = {}
        adapter_targets: dict[int, dict[str, Any]] = {}
        # _source_network_fallbacks builds one NIC per manifest adapter, in the
        # manifest's order, so a NIC's position here is its adapter's position
        # in vm_config.network_adapters -- which is what the engine indexes.
        source_index = {str(item.get("id") or ""): (position, item) for position, item in enumerate(source_nics)}
        requested_targets: dict[str, str] = {}
        for entry in mappings:
            source_nic_id = str(entry.get("source_nic_id") or "").strip()
            target_network_id = str(entry.get("target_network_id") or "").strip()
            if not source_nic_id and not target_network_id:
                continue
            common._ensure(bool(source_nic_id and target_network_id), 422, "invalid_restore", "Each network mapping requires source_nic_id and target_network_id")
            _collect_restore_mapping(requested_targets, source_nic_id, target_network_id, flag="--nic-network")
            position, source_nic = source_index.get(source_nic_id) or (None, None)
            common._ensure(source_nic is not None, 422, "invalid_restore", "Source network adapter not found", source_nic_id=source_nic_id)
            source_network = str(source_nic.get("source_network") or "").strip()
            common._ensure(bool(source_network), 422, "invalid_restore", "Source network adapter is missing a source network", source_nic_id=source_nic_id)
            target_network = target_network_ids.get(target_network_id)
            common._ensure(
                target_network is not None or target_network_id not in off_host_ids,
                404,
                "network_not_found",
                "Target network is not available on the selected host",
                target_network_id=target_network_id,
                host=(host or {}).get("name"),
                inventory_id=target_inventory_id,
            )
            common._ensure(
                target_network is not None,
                404,
                "network_not_found",
                f"Target network not found in inventory {restore_targets._inventory_label(target_inventory_id)}: {target_network_id}",
                target_network_id=target_network_id,
                inventory_id=target_inventory_id,
            )
            target_network_name = str(target_network.get("name") or "")
            resolved[source_network] = target_network_name
            adapter_targets[position] = {
                "index": position,
                "label": source_nic.get("label"),
                "source_network": source_network,
                "target_network": target_network_name,
            }
        for position, item in enumerate(source_nics):
            if position in adapter_targets:
                continue
            source_network = str(item.get("source_network") or "").strip()
            target_network_name = legacy.get(source_network) or (source_network if source_network in target_network_names else "")
            if not source_network or not target_network_name:
                continue
            adapter_targets[position] = {
                "index": position,
                "label": item.get("label"),
                "source_network": source_network,
                "target_network": target_network_name,
            }
            resolved.setdefault(source_network, target_network_name)
        missing = [
            str(item.get("label") or item.get("id") or "network adapter")
            for position, item in enumerate(source_nics)
            if str(item.get("source_network") or "").strip() and position not in adapter_targets
        ]
        common._ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for all source adapters", adapters=missing)
        return resolved, [adapter_targets[position] for position in sorted(adapter_targets)]

    if legacy:
        legacy = {
            **{
                source_network: source_network
                for source_network in source_networks
                if source_network not in legacy and source_network in target_network_names
            },
            **legacy,
        }
        missing = [source_network for source_network in source_networks if source_network not in legacy]
        common._ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for all source adapters", networks=missing)
        return legacy, []

    automatic = {
        source_network: source_network
        for source_network in source_networks
        if source_network in target_network_names
    }
    missing = [source_network for source_network in source_networks if source_network and source_network not in automatic]
    common._ensure(not missing or not target_networks, 422, "invalid_restore", "Network mappings are required for the selected restore target", networks=missing)
    return automatic, []


def _ensure_restore_network_map_targets(
    legacy: dict[str, str],
    *,
    source_networks: list[str],
    target_networks: list[dict[str, Any]],
    off_host_names: set[str],
    target_inventory_id: str,
    host: dict[str, Any] | None,
) -> None:
    source_network_set = set(source_networks)
    target_network_names = {str(item.get("name") or "") for item in target_networks}
    for source_network, target_network_name in legacy.items():
        common._ensure(
            source_network in source_network_set,
            422,
            "invalid_restore",
            f"Network map names a source network this restore point does not carry: {source_network} "
            f"(the point carries: {', '.join(sorted(source_network_set)) or 'none'})",
            source_network=source_network,
            networks=sorted(source_network_set),
        )
        if target_networks and target_network_name not in target_network_names:
            raise api_error(
                404,
                "network_not_found",
                (
                    "Target network is not available on the selected host"
                    if target_network_name in off_host_names
                    else f"Target network not found in inventory {restore_targets._inventory_label(target_inventory_id)}: {target_network_name}"
                ),
                inventory_id=target_inventory_id,
                host=(host or {}).get("name"),
                network=target_network_name,
            )


def _parse_restore_network_map(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        mappings: dict[str, str] = {}
        for source, target in value.items():
            source_name = str(source or "").strip()
            target_name = str(target or "").strip()
            if source_name and target_name:
                mappings[source_name] = target_name
        return mappings
    if not value:
        return {}
    if not isinstance(value, list):
        raise api_error(
            422,
            "invalid_restore",
            "Each --network-map value must use the form <source>=<target> or <source>:<target>",
        )
    mappings: dict[str, str] = {}
    for raw in value:
        text = str(raw or "")
        left, separator, right = text.partition("=")
        if separator != "=":
            left, separator, right = text.partition(":")
        source_name = left.strip()
        target_name = right.strip()
        common._ensure(
            separator in {"=", ":"} and bool(source_name) and bool(target_name),
            422,
            "invalid_restore",
            "Each --network-map value must use the form <source>=<target> or <source>:<target>",
            value=text,
        )
        _collect_restore_mapping(mappings, source_name, target_name, flag="--network-map", case_sensitive=True)
    return mappings


def _parse_restore_datastore_map(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        pairs = [(source, target) for source, target in value.items()]
    elif not value:
        return {}
    elif isinstance(value, list):
        pairs = []
        for raw in value:
            if isinstance(raw, dict):
                pairs.append((raw.get("source_datastore"), raw.get("target_datastore") or raw.get("target_datastore_id")))
                continue
            text = str(raw or "")
            left, separator, right = text.partition("=")
            if separator != "=":
                left, separator, right = text.partition(":")
            common._ensure(
                separator in {"=", ":"} and bool(left.strip()) and bool(right.strip()),
                422,
                "invalid_restore",
                "Each --datastore-map value must use the form <source>=<target> or <source>:<target>",
                value=text,
            )
            pairs.append((left, right))
    else:
        raise api_error(
            422,
            "invalid_restore",
            "Each --datastore-map value must use the form <source>=<target> or <source>:<target>",
        )

    mappings: dict[str, str] = {}
    for source, target in pairs:
        source_name = str(source or "").strip()
        target_name = str(target or "").strip()
        common._ensure(
            bool(source_name) and bool(target_name),
            422,
            "invalid_restore",
            "Each datastore mapping requires a source datastore and a target datastore",
        )
        _collect_restore_mapping(mappings, source_name, target_name, flag="--datastore-map")
    return mappings
