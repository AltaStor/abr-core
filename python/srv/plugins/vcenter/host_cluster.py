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

    def __init__(self, cluster_name: str, *, management_server: str = "", vcenter_name: str = "") -> None:
        self.cluster_name = str(cluster_name or "cluster")
        self.details = {"cluster": self.cluster_name}
        if not management_server:
            super().__init__(
                f"This ESXi host belongs to cluster '{self.cluster_name}'. Hosts that "
                "are part of a cluster cannot be registered or backed up directly; "
                "register the managing vCenter instead."
            )
            return
        self.details["management_server"] = management_server
        if vcenter_name:
            self.details["vcenter_inventory"] = vcenter_name
        super().__init__(
            f"This ESXi host belongs to cluster '{self.cluster_name}' of vCenter {management_server}; "
            f"{_reached_through(management_server, vcenter_name)}"
        )


class EsxHostClusterUnknownError(EsxHostInClusterError):
    code = "esx_host_cluster_unknown"

    def __init__(self, management_server: str, *, vcenter_name: str = "", reason: str = "") -> None:
        self.cluster_name = None
        self.management_server = management_server
        self.reason = reason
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


class EsxHostManagedError(EsxHostClusterUnknownError):
    code = "esx_host_managed_by_vcenter"

    def __init__(self, management_server: str, *, vcenter_name: str = "", reason: str = "") -> None:
        self.cluster_name = None
        self.management_server = management_server
        self.reason = reason
        self.details = {"management_server": management_server}
        if vcenter_name:
            self.details["vcenter_inventory"] = vcenter_name
        unasked = f" Inventory '{vcenter_name}' could not be asked about this host just now: {reason.rstrip('.')}." if reason else ""
        ValueError.__init__(
            self,
            f"This ESXi host is managed by vCenter {management_server}; "
            f"{_reached_through(management_server, vcenter_name)}{unasked}",
        )


def _reached_through(management_server: str, vcenter_name: str) -> str:
    through = (
        f"back up and restore its VMs through inventory '{vcenter_name}'"
        if vcenter_name
        else f"register vCenter {management_server} instead"
    )
    return (
        f"hosts managed by a vCenter are reached only through it, so {through}. If that vCenter is down, inventory "
        "add --bypass-vcenter (bypass_vcenter in the API) registers the host directly; that inventory stays until it "
        "is removed."
    )


def bypass_warning(management_server: str) -> str:
    return (
        f"This ESXi host is managed by vCenter {management_server} and is reached directly only because "
        f"--bypass-vcenter was given; remove this inventory once vCenter {management_server} is back: until then its "
        "VMs are listed twice, and a backup through it is refused while that vCenter answers and keeps the host in a "
        "cluster."
    )


def direct_host_refusal(
    node: Any, record: dict[str, Any], *, connect: Callable[..., Any], inventories: Iterable[dict[str, Any]]
) -> tuple[EsxHostInClusterError | None, str]:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    host = node.managed_host()
    management_server = str(host.get("management_server") or "")
    if metadata.get("bypass_vcenter"):
        return None, management_server
    cluster = node.clustered_host_name()
    if cluster and not management_server:
        return EsxHostInClusterError(cluster), ""
    if not management_server:
        return None, ""
    vcenter = registered_vcenter(management_server, str(record.get("id") or ""), inventories)
    vcenter_name = str((vcenter or {}).get("name") or "")
    reason = ""
    if vcenter is not None and not cluster:
        try:
            cluster = vcenter_cluster_of(host, record, vcenter, connect=connect)
        except EsxHostClusterUnknownError as exc:
            reason = exc.reason
    if cluster:
        return EsxHostInClusterError(cluster, management_server=management_server, vcenter_name=vcenter_name), management_server
    return EsxHostManagedError(management_server, vcenter_name=vcenter_name, reason=reason), management_server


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
    return vcenter_cluster_of(host, record, vcenter, connect=connect)


def vcenter_cluster_of(
    host: dict[str, Any], record: dict[str, Any], vcenter: dict[str, Any], *, connect: Callable[..., Any]
) -> str | None:
    management_server = str(host.get("management_server") or "")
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
