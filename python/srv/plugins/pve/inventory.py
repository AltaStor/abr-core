# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Registering a Proxmox VE cluster as an inventory, checking it, and letting it go.

An inventory is added with the address of one node and the root password, which sets the cluster up (setup.py); an
edit with the root password sets it up again. Every other check uses what the setup left: the API token and the SSH
key. The password is not kept.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Mapping

from ...core.mongo_db_wrapper import HYPERVISORS, catalog_records
from .pve import PLATFORM, PveError, PveNode, access_from_record
from .pve_api import PveApiError, PveAuthError, PveCertificateError, PvePermissionError, PveUnreachableError
from .setup import (
    PveSetupError,
    cluster_view,
    ensure_helper,
    package_path,
    restrict_key,
    set_up_cluster,
    tear_down,
    token_name,
)
from .node_helper import NodeHelperError
from .ssh import NodeShell, SshAuthError, SshCommandError, SshError, SshHostKeyError, SshUnreachableError

logger = logging.getLogger(__name__)

ROOT_USERS = ("root", "root@pam")


class PveAlreadyRegisteredError(RuntimeError):
    def __init__(self, *, scope: str, subject: str, existing_id: str, existing_name: str) -> None:
        what = f"Proxmox VE cluster {subject!r}" if scope == "cluster" else f"Proxmox VE node {subject!r}"
        super().__init__(
            f"{what} is already registered as inventory {existing_name!r}. Edit that inventory instead of adding a "
            "second one: two registrations of one cluster would protect the same VMs twice"
        )
        self.scope = scope
        self.subject = subject
        self.existing_id = existing_id
        self.existing_name = existing_name


class PveRegistrationError(RuntimeError):
    """Why a cluster cannot be registered or reached; reason is auth, host_key, certificate, permission, unreachable
    or setup. service and port name the access that failed (ssh or api). A setup that reached the nodes and failed on
    one of them has no service, and names the node, what failed there (failure) and apt's cause (apt), as
    PveSetupError has them. proof is what register returns, when a setup again finished and only the check of its new
    API token failed: the inventory has to keep that token."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        service: str | None = None,
        port: int | None = None,
        ports: list[tuple[str, int]] | None = None,
        node: str | None = None,
        failure: str | None = None,
        apt: str | None = None,
        proof: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.service = service
        self.port = port
        self.ports = ports or []
        self.node = node
        self.failure = failure
        self.apt = apt
        self.proof = proof


def failed_access(exc: BaseException | None) -> tuple[str | None, int | None]:
    """The service whose access failed, ssh or api, and its port, from the error and its causes. A command that ran on
    a node and failed there, such as apt through the node helper, is not an access failure: SSH got through."""
    while exc is not None:
        if isinstance(exc, SshError) and not isinstance(exc, (NodeHelperError, SshCommandError)):
            return "ssh", exc.port
        if isinstance(exc, PveApiError):
            return "api", None
        exc = exc.__cause__
    return None, None


def _failed_setup(exc: BaseException | None) -> PveSetupError | None:
    """The setup error in the error's causes that names the node it failed on, as a take-back wraps it."""
    while exc is not None:
        if isinstance(exc, PveSetupError) and (exc.node or exc.failure):
            return exc
        exc = exc.__cause__
    return None


def _metadata(record: Mapping[str, Any]) -> dict[str, Any]:
    return dict(record.get("metadata")) if isinstance(record.get("metadata"), dict) else {}


def root_password(record: Mapping[str, Any]) -> str:
    credentials = _metadata(record).get("credentials")
    return str((credentials or {}).get("password") or "") if isinstance(credentials, dict) else ""


def check_root_user(username: str) -> None:
    if str(username or "").strip() not in ROOT_USERS:
        raise ValueError(
            "A Proxmox VE inventory is added with root's password (user root@pam), used once to set the cluster up "
            "for AltaStor; AltaStor then uses its own SSH key and API token"
        )


def assert_cluster_is_new(record: Mapping[str, Any], cluster: str | None, nodes: list[str]) -> None:
    """Refuses a cluster, or a single node, that another inventory has registered already."""
    record_id = str(record.get("id") or "")
    wanted_nodes = {name.lower() for name in nodes}
    for existing in catalog_records(HYPERVISORS):
        if str(existing.get("id") or "") == record_id or str(existing.get("kind") or existing.get("type")) != PLATFORM:
            continue
        metadata = _metadata(existing)
        existing_cluster = str(metadata.get("cluster_name") or "")
        pve = metadata.get("pve") if isinstance(metadata.get("pve"), dict) else {}
        existing_nodes = {
            str(node.get("name") or "").lower() for node in pve.get("nodes") or [] if isinstance(node, dict)
        }
        same_cluster = bool(cluster) and existing_cluster.lower() == str(cluster).lower()
        shared_nodes = sorted(wanted_nodes & existing_nodes)
        if same_cluster or (not cluster and not existing_cluster and shared_nodes):
            raise PveAlreadyRegisteredError(
                scope="cluster" if cluster else "node",
                subject=str(cluster or shared_nodes[0]),
                existing_id=str(existing.get("id") or ""),
                existing_name=str(existing.get("name") or ""),
            )


def _registration_error(exc: BaseException, address: str) -> PveRegistrationError:
    service, port = failed_access(exc)
    if isinstance(exc, SshAuthError):
        message, reason = f"{exc}. Give the root password of the node at {address}", "auth"
    elif isinstance(exc, SshHostKeyError):
        message, reason = str(exc), "host_key"
    elif isinstance(exc, (SshUnreachableError, PveUnreachableError)):
        message, reason = str(exc), "unreachable"
    elif isinstance(exc, PveCertificateError):
        message, reason = str(exc), "certificate"
    elif isinstance(exc, PveAuthError):
        message, reason = str(exc), "auth"
    elif isinstance(exc, PvePermissionError):
        message = (
            f"{exc}. AltaStor's PVE user lacks a privilege; run inventory edit with the root password to set its role "
            "up again"
        )
        reason = "permission"
    else:
        message, reason = str(exc), "setup"
    ports = list(getattr(exc, "ports", None) or [])
    setup = _failed_setup(exc)
    finished = exc.setup if isinstance(exc, PveSetupError) else None
    return PveRegistrationError(
        message,
        reason=reason,
        service=service,
        port=port,
        ports=ports,
        node=setup.node if setup else None,
        failure=setup.failure if setup else None,
        apt=setup.apt if setup else None,
        proof=_proof(finished) if finished else None,
    )


def _proof(setup: Mapping[str, Any]) -> dict[str, Any]:
    nodes = list(setup["nodes"])
    return {
        "identity": {"cluster": setup["cluster_name"], "computer": nodes[0] if nodes else "", "nodes": nodes},
        "setup": setup,
    }


def register(record: Mapping[str, Any]) -> dict[str, Any]:
    """Sets the cluster up when the record carries the root password, and checks the stored access otherwise.

    Returns the proof of connection the inventory service applies: the cluster's identity, and after a setup what the
    record keeps from it.
    """
    metadata = _metadata(record)
    address = str(metadata.get("host") or "")
    password = root_password(record)
    if not password:
        return {"identity": test_connection(record)}
    previous = metadata.get("pve") if isinstance(metadata.get("pve"), dict) else None
    try:
        setup = set_up_cluster(
            inventory_id=str(record.get("id") or ""),
            inventory_name=str(record.get("name") or ""),
            address=address,
            root_password=password,
            api_port=int(metadata.get("port") or 8006),
            previous=previous,
            check_new=lambda cluster, nodes: assert_cluster_is_new(record, cluster, nodes),
            package=package_path(),
        )
    except PveAlreadyRegisteredError:
        raise
    except (SshError, PveApiError, PveSetupError, PveError) as exc:
        raise _registration_error(exc, address) from exc
    for warning in setup["warnings"]:
        logger.warning("Proxmox VE inventory %s: %s", record.get("name"), warning)
    return _proof(setup)


def apply_setup(record: Mapping[str, Any], proof: Mapping[str, Any]) -> dict[str, Any]:
    """The record with what a setup left in it, and without the root password."""
    setup = proof.get("setup") if isinstance(proof.get("setup"), dict) else None
    if setup is None:
        return dict(record)
    updated = dict(record)
    metadata = _metadata(record)
    credentials = dict(metadata.get("credentials")) if isinstance(metadata.get("credentials"), dict) else {}
    credentials["password"] = None
    metadata["credentials"] = credentials
    metadata["token"] = setup["token"]
    metadata["pve"] = setup["pve"]
    metadata["verify_ssl"] = True
    updated["metadata"] = metadata
    return updated


SET_UP_AGAIN = ". Set the cluster up again with abr inventory edit --password and root's password"


def test_connection(record: Mapping[str, Any]) -> dict[str, Any]:
    """Checks the API with the token and SSH with the key on every node that is up; returns the cluster's identity."""
    metadata = _metadata(record)
    address = str(metadata.get("host") or "")
    try:
        with PveNode.from_record(record) as node:
            identity = node.identity()
            online = {
                str(item.get("name"))
                for item in node.cluster_status()
                if item.get("type") == "node" and item.get("online")
            }
            for name in sorted(online):
                node.shell(name).helper.version()
    except (PveAuthError, SshAuthError) as exc:
        service, port = failed_access(exc)
        raise PveRegistrationError(f"{exc}{SET_UP_AGAIN}", reason="auth", service=service, port=port) from exc
    except (SshError, PveApiError, PveError) as exc:
        raise _registration_error(exc, address) from exc
    return identity


def check_node_access(node: PveNode) -> None:
    online = sorted(
        str(item.get("name")) for item in node.cluster_status() if item.get("type") == "node" and item.get("online")
    )
    failures: list[tuple[str, BaseException]] = []
    for name in online:
        try:
            node.shell(name).helper.version()
        except (SshError, PveError) as exc:
            failures.append((name, exc))
    if not failures:
        return
    detail = "; ".join(f"{name}: {exc}" for name, exc in failures)
    fix = SET_UP_AGAIN if any(isinstance(exc, SshAuthError) for _name, exc in failures) else ""
    raise PveError(f"SSH to the cluster's nodes fails, so no backup or restore can run on them: {detail}{fix}")


def _bring_helper_up_to_date(shell: NodeShell, package: Path | None, inventory_name: str) -> None:
    """Replaces a node helper older than this appliance's before a rescan asks it for the nodes and certificates.
    An older helper may tell less: one before 1.0.29 names no certificate of a node that is not in a cluster.
    A helper that cannot be replaced, as on a cluster without quorum, answers as it is."""
    try:
        ensure_helper(shell, package)
    except NodeHelperError as exc:
        logger.warning(
            "Proxmox VE inventory %s: the node helper on %s stays as it is: %s", inventory_name, shell.address, exc
        )


def refresh_access(record: dict[str, Any]) -> list[str]:
    """Brings the inventory's nodes and API certificates up to date, read over SSH from the first node AltaStor has
    pinned that answers: a node that joined gets its address and host keys, a node that left goes, and renewed
    certificates replace the old ones. No password is needed. An older node helper is replaced by this appliance's
    first. Changes the record's metadata in place, for the caller to save; returns what changed."""
    access = access_from_record(record)
    failures = []
    for node in access.nodes:
        address = str(node.get("address") or node.get("name"))
        try:
            with NodeShell(
                address,
                port=access.ssh_port,
                private_key=access.ssh_key,
                host_keys=[str(key) for key in node.get("host_keys") or []],
            ) as shell:
                pve = _metadata(record).get("pve") or {}
                package = package_path()
                restricted = restrict_key(
                    shell,
                    ssh_key=access.ssh_key,
                    source=str(pve.get("key_source") or ""),
                    inventory_id=str(record.get("id") or ""),
                    package=package,
                )
                _bring_helper_up_to_date(shell, package, str(record.get("name") or ""))
                nodes, certificates = cluster_view(shell, access.nodes)
            break
        except (SshError, PveSetupError, ValueError) as exc:
            failures.append(f"{node.get('name')}: {exc}")
    else:
        raise PveError("No node of the cluster could tell its nodes and certificates: " + "; ".join(failures))

    known = {str(node.get("name")): node for node in access.nodes}
    current = {node["name"]: node for node in nodes}
    changes = ["the SSH key now runs only AltaStor's node helper"] if restricted else []
    changes += [f"node {name} at {node['address']} joined" for name, node in current.items() if name not in known]
    changes += [f"node {name} left" for name in known if name not in current]
    changes += [
        f"node {name} has a new address, {node['address']}"
        for name, node in current.items()
        if name in known and known[name].get("address") and known[name].get("address") != node["address"]
    ]
    changes += [
        f"node {name} has new SSH host keys"
        for name, node in current.items()
        if name in known and node["host_keys"] != list(known[name].get("host_keys") or [])
    ]
    if certificates != access.certificates:
        changes.append("the API certificates changed")
    if changes:
        metadata = dict(_metadata(record))
        metadata["pve"] = {**(metadata.get("pve") or {}), "nodes": nodes, "certificates": certificates}
        record["metadata"] = metadata
        logger.info("Proxmox VE inventory %s: %s", record.get("name"), "; ".join(changes))
    return changes


def release(record: Mapping[str, Any]) -> list[str]:
    """Removes the inventory's token and SSH key from the cluster, as far as a node answers; returns warnings."""
    try:
        access = access_from_record(record)
    except PveError:
        return []
    inventory_id = str(record.get("id") or "")
    failures = []
    for node in access.nodes:
        try:
            with NodeShell(
                str(node.get("address") or node.get("name")),
                port=access.ssh_port,
                private_key=access.ssh_key,
                host_keys=[str(key) for key in node.get("host_keys") or []],
            ) as shell:
                removed = tear_down(shell, inventory_id, access.storage)
        except (SshError, PveSetupError) as exc:
            failures.append(f"{node.get('name')}: {exc}")
            continue
        logger.info("Proxmox VE inventory %s: removed %s", record.get("name"), ", ".join(removed) or "nothing")
        return []
    warning = (
        f"Could not remove AltaStor's API token and SSH key from the Proxmox VE cluster ({'; '.join(failures)}). "
        f"Remove the token abr@pve!{token_name(inventory_id)} and the root SSH key marked {inventory_id} by hand"
        + (f", and the storage with pvesm remove {access.storage}" if access.storage != "abr" else "")
    )
    logger.warning("%s", warning)
    return [warning]
