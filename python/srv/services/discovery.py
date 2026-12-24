# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

import logging
import time
from typing import Any

from ..core.mongo_db_wrapper import RESOURCES_BY_HV
from .helpers import deterministic_seed

discovery_logger = logging.getLogger(__name__)


def generate_discovery(hypervisor_id: str, hypervisor_name: str) -> list[dict[str, Any]]:
    return generate_inventory_discovery("generic", hypervisor_id, hypervisor_name)


def generate_inventory_discovery(
    inventory_type: str,
    hypervisor_id: str,
    hypervisor_name: str,
) -> list[dict[str, Any]]:
    seed = deterministic_seed(hypervisor_id)
    vm_count = (seed % 3) + 2
    resources: list[dict[str, Any]] = []
    host_count = 1 + (seed % 2)
    cluster_count = 1

    resources.append(
        {
            "resource_type": "hypervisor",
            "external_id": hypervisor_id,
            "name": hypervisor_name,
            "payload": {
                "inventory": inventory_type,
                "poll_metadata": {"seed": seed, "source": "poll_resources"},
            },
        }
    )

    for cluster_index in range(1, cluster_count + 1):
        cluster_name = f"{hypervisor_name}-cluster-{cluster_index}"
        resources.append(
            {
                "resource_type": "cluster",
                "external_id": f"{hypervisor_id}-cluster-{cluster_index}",
                "name": cluster_name,
                "payload": {
                    "inventory": inventory_type,
                },
            }
        )

    for host_index in range(1, host_count + 1):
        datastores = [f"datastore{host_index}", f"datastore{host_index + 1}"]
        # Every host carries the port groups its VMs' NICs use, plus one switch
        # of its own — so restore targets differ per host the way they do on real
        # hosts with standard (per-host) virtual switches.
        networks = ["prod-net", "backup-net", f"host{host_index}-local"]
        resources.append(
            {
                "resource_type": "host",
                "external_id": f"{hypervisor_id}-host-{host_index}",
                "name": f"{hypervisor_name}-host-{host_index}",
                "payload": {
                    "cluster_external_id": f"{hypervisor_id}-cluster-1",
                    "inventory": inventory_type,
                    "datastores": datastores,
                    "networks": networks,
                },
            }
        )

    for i in range(1, vm_count + 1):
        vm_id = f"{hypervisor_id}-vm-{i}"
        resources.append(
            {
                "resource_type": "virtual_machine",
                "external_id": vm_id,
                "name": f"vm-{i}",
                "payload": {
                    "vcpus": 2 + (i % 4),
                    "memory_gb": 4 + (i * 2),
                    "state": "running" if i % 2 == 0 else "stopped",
                    "related_metadata": {"discovered_from": hypervisor_name},
                    "host_external_id": f"{hypervisor_id}-host-{((i - 1) % host_count) + 1}",
                    "cluster_external_id": f"{hypervisor_id}-cluster-1",
                },
            }
        )

        disk_count = 1 + (i % 2)
        for d in range(1, disk_count + 1):
            resources.append(
                {
                    "resource_type": "disk",
                    "external_id": f"{vm_id}-disk-{d}",
                    "name": f"{vm_id}-disk-{d}",
                    "payload": {
                        "vm_id": vm_id,
                        "size_gb": 40 * d,
                        "bus": "scsi",
                        "related_metadata": {"attached_to_vm": vm_id},
                    },
                }
            )

        nic_count = 1 + ((seed + i) % 2)
        for n in range(1, nic_count + 1):
            resources.append(
                {
                    "resource_type": "network_adapter",
                    "external_id": f"{vm_id}-nic-{n}",
                    "name": f"{vm_id}-nic-{n}",
                    "payload": {
                        "vm_id": vm_id,
                        "network": "prod-net" if n == 1 else "backup-net",
                        "mac": f"02:00:00:{i:02x}:{n:02x}:{(seed % 255):02x}",
                        "related_metadata": {"adapter_index": n},
                    },
                }
            )

    return resources


def build_vcenter_resources(hv: dict[str, Any]) -> list[dict[str, Any]]:
    metadata = hv.get("metadata", {})
    credentials = metadata.get("credentials", {})
    host = metadata.get("host")
    port = int(metadata.get("port", 443))
    verify_ssl = bool(metadata.get("verify_ssl", False))
    username = credentials.get("username")
    password = credentials.get("password")

    if not host or not username or not password:
        raise ValueError("Saved vCenter registration is missing host or credentials")

    try:
        from ..plugins.vcenter.vcenter import VCenterNode
    except ModuleNotFoundError as exc:
        if exc.name in {"pyVim", "pyVmomi"}:
            raise RuntimeError(
                "vCenter support requires pyVmomi/pyVim to be installed"
            ) from exc
        raise

    try:
        with VCenterNode(host, username, password, port=port, verify_ssl=verify_ssl) as node:
            node.known_vms = _known_vms(str(hv.get("id") or ""))
            inventory = node.get_inventory()
            hosts = node.list_hosts()
    except Exception as exc:
        raise RuntimeError(f"Unable to query vCenter inventory from {host}:{port}: {exc}") from exc

    resources: list[dict[str, Any]] = [
        {
            "resource_type": "hypervisor",
            "external_id": hv["id"],
            "name": hv["name"],
            "payload": {
                "inventory": "vcenter",
                "host": host,
                "endpoint": hv["endpoint"],
            },
        }
    ]

    # A VM's cluster is the cluster of the host it runs on, so carry it across
    # from the host list rather than re-querying vCenter per VM.
    cluster_by_host = {
        str(host_item.get("name")): host_item.get("cluster") for host_item in hosts
    }

    for host_item in hosts:
        cluster_name = host_item.get("cluster")
        resources.append(
            {
                "resource_type": "host",
                "external_id": str(host_item.get("name")),
                "name": str(host_item.get("name")),
                "payload": {
                    "datacenter": host_item.get("datacenter"),
                    "cluster_name": cluster_name,
                    "cluster_external_id": cluster_name,
                    # Display-only: hosts added by address are named after their
                    # IP, so show the friendly DNS name where vCenter knows one.
                    "dns_name": host_item.get("dns_name"),
                    "datastores": host_item.get("datastores", []),
                    # Capacity/free space per datastore name, straight from
                    # vCenter (VCenterNode.list_hosts) — restore-target
                    # capacity checks read this back via _build_restore_target_datastores.
                    "datastore_capacity": host_item.get("datastore_capacity", {}),
                    # Port groups this host's virtual switches expose — what a
                    # restore's network mapping is validated and scoped against.
                    "networks": host_item.get("networks", []),
                },
            }
        )

    for vm in inventory["virtual_machines"]:
        vm_id = vm["vm_id"]
        resources.append(
            {
                "resource_type": "virtual_machine",
                "external_id": vm_id,
                "name": vm["name"],
                "payload": {
                    "power_state": vm["power_state"],
                    "num_cpu": vm["num_cpu"],
                    "memory_mb": vm["memory_mb"],
                    "guest_os": vm["guest_os"],
                    "ip_address": vm.get("ip_address") or None,
                    "firmware": vm.get("firmware"),
                    # The inventory tree nests VMs under their host (and takes the
                    # datacenter from that host), so this linkage is what makes a
                    # multi-host vCenter render instead of showing an empty tree.
                    "host_name": vm.get("host"),
                    # Cluster of the VM's host — groups the tree by cluster the
                    # way vSphere does. None for a standalone host.
                    "cluster_name": cluster_by_host.get(str(vm.get("host") or "")),
                    "cluster_external_id": cluster_by_host.get(str(vm.get("host") or "")),
                    "connection_state": vm.get("connection_state"),
                    # What finds this very VM again: names and BIOS UUIDs repeat.
                    "instance_uuid": vm.get("instance_uuid"),
                    "moref": vm.get("moref"),
                },
            }
        )

    for disk in inventory["disks"]:
        resources.append(
            {
                "resource_type": "disk",
                "external_id": disk["external_id"],
                "name": disk["name"],
                "payload": {
                    "vm_id": disk["vm_id"],
                    "capacity_gb": disk["capacity_gb"],
                    "capacity_bytes": disk.get("capacity_bytes"),
                    "datastore_path": disk["datastore_path"],
                    "uuid": disk["uuid"],
                    "source_disk_type_code": disk.get("source_disk_type_code"),
                    "source_disk_type_name": disk.get("source_disk_type_name"),
                    "source_disk_eager_zeroed": disk.get("source_disk_eager_zeroed"),
                },
            }
        )

    for nic in inventory["network_adapters"]:
        resources.append(
            {
                "resource_type": "network_adapter",
                "external_id": nic["external_id"],
                "name": nic["name"],
                "payload": {
                    "vm_id": nic["vm_id"],
                    "mac": nic["mac"],
                    "network": nic["network"],
                    "connected": nic["connected"],
                },
            }
        )

    return resources


def _known_vms(hypervisor_id: str) -> dict[str, dict[str, Any]]:
    """The VM records of the inventory's last scan by ID, with the name, instance UUID and MoRef each had."""
    known: dict[str, dict[str, Any]] = {}
    for (resource_type, external_id), resource in list(RESOURCES_BY_HV.get(hypervisor_id, {}).items()):
        if resource_type == "virtual_machine" and isinstance(resource, dict):
            payload = resource.get("payload") if isinstance(resource.get("payload"), dict) else {}
            known[str(external_id)] = {
                "name": resource.get("name"),
                "instance_uuid": payload.get("instance_uuid"),
                "moref": payload.get("moref"),
            }
    return known


def _last_known_guest_os(hypervisor_id: str, vm_id: str) -> str:
    known = RESOURCES_BY_HV.get(hypervisor_id, {}).get(("virtual_machine", vm_id))
    if not isinstance(known, dict):
        return ""
    payload = known.get("payload") if isinstance(known.get("payload"), dict) else {}
    return str(payload.get("guest_os") or "")


def _known_vm_counts(hypervisor_id: str) -> dict[str, int]:
    """How many VMs each node had at the inventory's last scan, by node name in lower case."""
    counts: dict[str, int] = {}
    for (resource_type, _external_id), resource in RESOURCES_BY_HV.get(hypervisor_id, {}).items():
        payload = resource.get("payload") if isinstance(resource, dict) else None
        if resource_type == "virtual_machine" and isinstance(payload, dict) and payload.get("host_name"):
            node = str(payload["host_name"]).lower()
            counts[node] = counts.get(node, 0) + 1
    return counts


def build_hyperv_resources(hv: dict[str, Any]) -> list[dict[str, Any]]:
    metadata = hv.get("metadata", {})
    credentials = metadata.get("credentials", {})
    host = metadata.get("host")
    username = credentials.get("username")
    password = credentials.get("password")

    if not host or not username or not password:
        raise ValueError("Saved Hyper-V registration is missing host or credentials")

    from ..plugins.hyperv import HyperVNode
    from ..plugins.hyperv.hyperv import node_options, protocol_recorder, record_kerberos_names

    started = time.monotonic()
    discovery_logger.info("Hyper-V discovery of inventory %s (%s) started", hv.get("name"), host)
    try:
        with HyperVNode(
            str(host),
            str(username),
            str(password),
            on_protocol_detected=protocol_recorder(str(hv.get("id") or "")),
            **node_options(metadata),
        ) as node:
            node.known_vm_counts = _known_vm_counts(str(hv.get("id") or ""))
            cluster_name = node.cluster_name
            # The nodes are signed in to next, by their addresses, and Kerberos needs their names for that.
            # An account that may not use NTLM could not scan a cluster if they were asked for afterwards.
            try:
                record_kerberos_names(str(hv.get("id") or ""), node.learn_kerberos_names())
            except Exception as exc:
                discovery_logger.warning(
                    "Hyper-V inventory %s: could not learn what Kerberos needs, so what is known stays: %s",
                    hv.get("name"),
                    exc,
                )
            inventory = node.get_inventory()
            hosts = node.list_hosts()
    except Exception as exc:
        discovery_logger.warning(
            "Hyper-V discovery of inventory %s (%s) failed after %.1fs: %s",
            hv.get("name"),
            host,
            time.monotonic() - started,
            exc,
        )
        raise
    discovery_logger.info(
        "Hyper-V discovery of inventory %s (%s) found %s: %d host(s), %d VM(s), %d disk(s), "
        "%d network adapter(s) in %.1fs",
        hv.get("name"),
        host,
        f"cluster {cluster_name}" if cluster_name else "a standalone host",
        len(hosts),
        len(inventory["virtual_machines"]),
        len(inventory["disks"]),
        len(inventory["network_adapters"]),
        time.monotonic() - started,
    )

    resources: list[dict[str, Any]] = [
        {
            "resource_type": "hypervisor",
            "external_id": hv["id"],
            "name": hv["name"],
            "payload": {
                "inventory": "hyper-v",
                "host": host,
                "endpoint": hv.get("endpoint"),
                "cluster_name": cluster_name,
            },
        }
    ]

    hosts = _known_names_of_unavailable_nodes(hv, hosts)

    if cluster_name:
        resources.append(
            {
                "resource_type": "cluster",
                "external_id": cluster_name,
                "name": cluster_name,
                "payload": {"node_count": len(hosts)},
            }
        )

    for host_item in hosts:
        resources.append(
            {
                "resource_type": "host",
                "external_id": str(host_item.get("name")),
                "name": str(host_item.get("name")),
                "payload": {
                    "datacenter": host_item.get("datacenter"),
                    "cluster_name": host_item.get("cluster"),
                    "cluster_external_id": host_item.get("cluster"),
                    "dns_name": host_item.get("dns_name"),
                    "version": host_item.get("version"),
                    "datastores": host_item.get("datastores", []),
                    "datastore_capacity": host_item.get("datastore_capacity", {}),
                    "networks": host_item.get("networks", []),
                    "status": host_item.get("status"),
                },
            }
        )

    for vm in inventory["virtual_machines"]:
        owner = str(vm.get("owner_node") or vm.get("host") or "")
        guest_os = str(vm.get("guest_os") or "") or _last_known_guest_os(
            str(hv["id"]), str(vm["vm_id"])
        )
        resources.append(
            {
                "resource_type": "virtual_machine",
                "external_id": vm["vm_id"],
                "name": vm["name"],
                "payload": {
                    "power_state": vm["power_state"],
                    "num_cpu": vm["num_cpu"],
                    "memory_mb": vm["memory_mb"],
                    "guest_os": guest_os,
                    "ip_address": vm.get("ip_address") or None,
                    "firmware": vm.get("firmware"),
                    "generation": vm.get("generation"),
                    "version": vm.get("version"),
                    "checkpoints": vm.get("checkpoints"),
                    "config_path": vm.get("config_path"),
                    "checkpoint_path": vm.get("checkpoint_path"),
                    "host_name": owner,
                    "cluster_name": cluster_name if vm.get("clustered") else None,
                    "cluster_external_id": cluster_name if vm.get("clustered") else None,
                    "clustered": bool(vm.get("clustered")),
                },
            }
        )

    for disk in inventory["disks"]:
        resources.append(
            {
                "resource_type": "disk",
                "external_id": disk["external_id"],
                "name": disk["name"],
                "payload": {
                    "vm_id": disk["vm_id"],
                    "capacity_gb": disk["capacity_gb"],
                    "capacity_bytes": disk.get("capacity_bytes"),
                    "datastore_path": disk["datastore_path"],
                    "uuid": disk["uuid"],
                    "source_disk_type_code": disk.get("source_disk_type_code"),
                    "source_disk_type_name": disk.get("source_disk_type_name"),
                    "source_disk_eager_zeroed": disk.get("source_disk_eager_zeroed"),
                    "controller": disk.get("controller"),
                    "file_bytes": disk.get("file_bytes"),
                    "parent_path": disk.get("parent_path"),
                },
            }
        )

    for nic in inventory["network_adapters"]:
        resources.append(
            {
                "resource_type": "network_adapter",
                "external_id": nic["external_id"],
                "name": nic["name"],
                "payload": {
                    "vm_id": nic["vm_id"],
                    "mac": nic["mac"],
                    "network": nic["network"],
                    "connected": nic["connected"],
                    "dynamic_mac": nic.get("dynamic_mac"),
                },
            }
        )

    unavailable = {
        str(host_item.get("name") or "").lower(): str(host_item.get("name") or "")
        for host_item in hosts
        if host_item.get("status") == "unavailable"
    }
    if unavailable:
        resources.extend(_kept_from_unavailable_nodes(hv, resources, unavailable))
    return resources


def build_pve_resources(hv: dict[str, Any]) -> list[dict[str, Any]]:
    from ..core.mongo_db_wrapper import update_hypervisor_unless_reconnected
    from ..plugins.pve.inventory import SET_UP_AGAIN, check_node_access, refresh_access
    from ..plugins.pve.pve import PveError, PveNode
    from ..plugins.pve.pve_api import PveAuthError

    started = time.monotonic()
    discovery_logger.info("Proxmox VE discovery of inventory %s started", hv.get("name"))
    # Nodes that joined and renewed API certificates, read over SSH before the API is used.
    try:
        if refresh_access(hv):
            update_hypervisor_unless_reconnected(hv, {"metadata": hv["metadata"]})
    except Exception as exc:
        discovery_logger.warning(
            "Proxmox VE inventory %s: could not read its nodes and certificates over SSH: %s", hv.get("name"), exc
        )
    try:
        with PveNode.from_record(hv) as node:
            hosts = node.list_hosts()
            inventory = node.get_inventory()
            cluster_name = node.cluster_name
            check_node_access(node)
    except Exception as exc:
        discovery_logger.warning(
            "Proxmox VE discovery of inventory %s failed after %.1fs: %s",
            hv.get("name"),
            time.monotonic() - started,
            exc,
        )
        if isinstance(exc, PveAuthError):
            raise PveError(f"{exc}{SET_UP_AGAIN}") from exc
        raise
    discovery_logger.info(
        "Proxmox VE discovery of inventory %s found %s: %d node(s), %d VM(s), %d disk(s), %d network adapter(s) "
        "in %.1fs",
        hv.get("name"),
        f"cluster {cluster_name}" if cluster_name else "a single node",
        len(hosts),
        len(inventory["virtual_machines"]),
        len(inventory["disks"]),
        len(inventory["network_adapters"]),
        time.monotonic() - started,
    )
    metadata = hv.get("metadata") if isinstance(hv.get("metadata"), dict) else {}
    resources: list[dict[str, Any]] = [
        {
            "resource_type": "hypervisor",
            "external_id": hv["id"],
            "name": hv["name"],
            "payload": {
                "inventory": "proxmox-ve",
                "host": metadata.get("host"),
                "endpoint": hv.get("endpoint"),
                "cluster_name": cluster_name,
            },
        }
    ]
    if cluster_name:
        resources.append(
            {
                "resource_type": "cluster",
                "external_id": cluster_name,
                "name": cluster_name,
                "payload": {"node_count": len(hosts)},
            }
        )
    for host_item in hosts:
        resources.append(
            {
                "resource_type": "host",
                "external_id": host_item["name"],
                "name": host_item["name"],
                "payload": {
                    "datacenter": None,
                    "cluster_name": cluster_name,
                    "cluster_external_id": cluster_name,
                    "dns_name": host_item.get("dns_name"),
                    "address": host_item.get("address"),
                    "version": host_item.get("version"),
                    # Storages that hold VM disks: where a restore can put them.
                    "datastores": host_item.get("datastores", []),
                    "datastore_capacity": host_item.get("datastore_capacity", {}),
                    "networks": host_item.get("networks", []),
                    "backup_storage_active": host_item.get("backup_storage_active"),
                    "cpu_count": host_item.get("cpu_count"),
                    "memory_bytes": host_item.get("memory_bytes"),
                    "status": host_item.get("status"),
                },
            }
        )
    unread: set[str] = set()
    for vm in inventory["virtual_machines"]:
        if not vm.get("config_read", True):
            unread.add(str(vm["vm_id"]))
        resources.append(
            {
                "resource_type": "virtual_machine",
                "external_id": vm["vm_id"],
                "name": vm["name"],
                "payload": {
                    "power_state": vm["power_state"],
                    "num_cpu": vm["num_cpu"],
                    "memory_mb": vm["memory_mb"],
                    "guest_os": vm["guest_os"],
                    "os_type": vm.get("os_type"),
                    "ip_address": vm.get("ip_address"),
                    "firmware": vm.get("firmware"),
                    "machine": vm.get("machine"),
                    "host_name": vm.get("host"),
                    "cluster_name": cluster_name,
                    "cluster_external_id": cluster_name,
                    "template": vm.get("template"),
                    "lock": vm.get("lock"),
                    "ha_state": vm.get("ha_state"),
                    "tags": vm.get("tags"),
                    "pool": vm.get("pool"),
                    "guest_agent": vm.get("guest_agent"),
                    "cdrom_drives": vm.get("cdrom_drives"),
                    "unused_volumes": vm.get("unused_volumes"),
                    "config_digest": vm.get("config_digest"),
                },
            }
        )
    for disk in inventory["disks"]:
        resources.append(
            {
                "resource_type": "disk",
                "external_id": disk["external_id"],
                "name": disk["name"],
                "payload": {
                    key: disk.get(key)
                    for key in (
                        "vm_id", "capacity_gb", "capacity_bytes", "datastore_path", "uuid", "controller", "drive_id",
                        "storage", "format", "backup",
                    )
                },
            }
        )
    for nic in inventory["network_adapters"]:
        resources.append(
            {
                "resource_type": "network_adapter",
                "external_id": nic["external_id"],
                "name": nic["name"],
                "payload": {
                    key: nic.get(key) for key in ("vm_id", "mac", "network", "connected", "model", "vlan", "firewall")
                },
            }
        )
    if unread:
        # The API reads a VM's configuration on the VM's node; while that node is down its disks are as found last time.
        previous = dict(list(RESOURCES_BY_HV.get(str(hv.get("id") or ""), {}).items()))
        for (resource_type, _external_id), item in previous.items():
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            if resource_type in ("disk", "network_adapter") and str(payload.get("vm_id") or "") in unread:
                kept = ("resource_type", "external_id", "name", "payload")
                resources.append({key: item[key] for key in kept if key in item})
    return resources


def _known_names_of_unavailable_nodes(hv: dict[str, Any], hosts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    previous = dict(list(RESOURCES_BY_HV.get(str(hv.get("id") or ""), {}).items()))
    known = {
        str(external_id).lower(): str(external_id)
        for resource_type, external_id in previous
        if resource_type == "host" and str(external_id)
    }
    named = []
    for host_item in hosts:
        name = str(host_item.get("name") or "")
        if host_item.get("status") == "unavailable" and known.get(name.lower(), name) != name:
            host_item = {**host_item, "name": known[name.lower()]}
        named.append(host_item)
    return named


def _kept_from_unavailable_nodes(
    hv: dict[str, Any], resources: list[dict[str, Any]], unavailable: dict[str, str]
) -> list[dict[str, Any]]:
    previous = dict(list(RESOURCES_BY_HV.get(str(hv.get("id") or ""), {}).items()))
    listed = {(item["resource_type"], str(item["external_id"])) for item in resources}
    kept_vms: set[str] = set()
    kept: list[dict[str, Any]] = []
    for (resource_type, external_id), item in previous.items():
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        if resource_type != "virtual_machine" or (resource_type, str(external_id)) in listed:
            continue
        if str(payload.get("host_name") or "").lower() not in unavailable:
            continue
        kept_vms.add(str(external_id))
        kept.append({key: item[key] for key in ("resource_type", "external_id", "name", "payload") if key in item})
    for (resource_type, external_id), item in previous.items():
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        if resource_type not in ("disk", "network_adapter") or (resource_type, str(external_id)) in listed:
            continue
        if str(payload.get("vm_id") or "") in kept_vms:
            kept.append({key: item[key] for key in ("resource_type", "external_id", "name", "payload") if key in item})
    if kept_vms:
        discovery_logger.warning(
            "Hyper-V discovery of inventory %s kept %d VM(s) of the node(s) that did not answer (%s) as they were "
            "found last time, so their jobs keep running; they are listed again as soon as the node answers",
            hv.get("name"),
            len(kept_vms),
            ", ".join(sorted(unavailable.values())),
        )
    return kept
