# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import socket
from collections.abc import Callable, Iterable
from typing import Any

from ...core.server_defaults import env_int


class EsxHostInClusterError(ValueError):
    """A standalone ESXi host that belongs to a cluster was registered/used.

    Such a host is managed by a vCenter; backing it up via a direct connection
    is unreliable (DRS/vMotion can move its VMs away mid-job), so the managing
    vCenter must be registered instead.
    """

    code = "esx_host_in_cluster"

    def __init__(self, cluster_name: str) -> None:
        self.cluster_name = str(cluster_name or "cluster")
        self.details = {"cluster": self.cluster_name}
        super().__init__(
            f"This ESXi host belongs to cluster '{self.cluster_name}'. Hosts that "
            "are part of a cluster cannot be registered or backed up directly; "
            "register the managing vCenter instead."
        )


class EsxHostClusterUnknownError(EsxHostInClusterError):
    code = "esx_host_cluster_unknown"

    def __init__(self, management_server: str, *, vcenter_name: str = "", reason: str = "") -> None:
        self.cluster_name = None
        self.management_server = management_server
        self.details = {"management_server": management_server}
        if vcenter_name:
            self.details["vcenter_inventory"] = vcenter_name
            message = (
                f"This ESXi host is managed by vCenter {management_server} (inventory '{vcenter_name}'), which "
                f"could not be asked whether the host belongs to a cluster: {reason.rstrip('.')}. Hosts that are part of a "
                f"cluster cannot be registered or backed up directly; back up its VMs through inventory "
                f"'{vcenter_name}', or try again once that vCenter answers."
            )
        else:
            message = (
                f"This ESXi host is managed by vCenter {management_server}, which is not registered on this "
                "server, so whether the host belongs to a cluster cannot be checked. Hosts that are part of a "
                f"cluster cannot be registered or backed up directly; register vCenter {management_server} instead."
            )
        ValueError.__init__(self, message)


def addresses_of(value: Any) -> set[str]:
    name = str(value or "").strip().lower()
    if not name:
        return set()
    found = {name}
    try:
        found |= {str(info[4][0]) for info in socket.getaddrinfo(name, None)}
    except OSError:
        pass
    return found


def is_vsphere_record(record: dict[str, Any]) -> bool:
    return str(record.get("type") or "").strip().lower() == "vsphere" or str(record.get("kind") or "").strip().lower() == "vcenter"


def registered_vcenter(management_server: str, own_id: str, inventories: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    wanted = addresses_of(management_server)
    for record in inventories:
        if str(record.get("id") or "") == own_id or not is_vsphere_record(record):
            continue
        metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        if addresses_of(metadata.get("host") or record.get("address")) & wanted:
            return record
    return None


def direct_host_cluster(
    node: Any, record: dict[str, Any], *, connect: Callable[..., Any], inventories: Iterable[dict[str, Any]]
) -> str | None:
    cluster = node.clustered_host_name()
    if cluster:
        return cluster
    host = node.managed_host()
    management_server = str(host.get("management_server") or "")
    if not management_server:
        return None
    vcenter = registered_vcenter(management_server, str(record.get("id") or ""), inventories)
    if vcenter is None:
        raise EsxHostClusterUnknownError(management_server)
    metadata = vcenter.get("metadata") if isinstance(vcenter.get("metadata"), dict) else {}
    credentials = metadata.get("credentials") if isinstance(metadata.get("credentials"), dict) else {}
    own_metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    address = str(metadata.get("host") or vcenter.get("address") or "")
    port = int(metadata.get("port", 443) or 443)
    try:
        try:
            with socket.create_connection((address, port), timeout=env_int("ALTASTOR_INVENTORY_CONNECT_TIMEOUT_SECONDS")):
                pass
        except OSError as exc:
            raise ConnectionError(f"{address}:{port} is not reachable from the backup server") from exc
        with connect(
            address,
            str(credentials.get("username") or ""),
            str(credentials.get("password") or ""),
            port=port,
            verify_ssl=bool(metadata.get("verify_ssl", False)),
        ) as center:
            return center.cluster_of_host(str(host.get("uuid") or ""), str(own_metadata.get("host") or record.get("address") or ""))
    except Exception as exc:
        raise EsxHostClusterUnknownError(
            management_server,
            vcenter_name=str(vcenter.get("name") or vcenter.get("id") or ""),
            reason=str(getattr(exc, "msg", "") or exc) or type(exc).__name__,
        ) from exc
