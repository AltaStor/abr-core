# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The one-time setup of a Proxmox VE cluster for AltaStor, from the root password.

The admin gives the address of one node and its root password. abr-core logs in with the password once and:

1. checks that the node runs PVE 9 and that its cluster is not registered already;
2. writes abr-node-helper to /etc/pve/priv, and installs the inventory's SSH key in root's authorized_keys, which PVE
   shares across the cluster through /etc/pve, limited to abr-core's address and to the helper as its forced command
   (see node_helper.py);
3. pins what the cluster tells about itself over that connection: every node's SSH host keys and the certificates of
   the REST API, the cluster's root CA and any certificate a node has in place of the one the CA issued;
4. installs the abr-pve-backup package on every node with SSH, the new key and the helper, then adds the storage of
   this server, abr-<id> (see storage_name), in this order, since a node without the package complains about an
   unknown storage type on every command;
5. creates the PVE user abr@pve with its own role, granted on /, and an API token for this inventory;
6. checks the token through the API.

The password is not kept. Setting up again, with inventory edit and the root password, keeps the key and the pinned
host keys, replaces the token, and brings the role, the package and the storage up to date. The token is replaced last,
once the API of the node at the given address answers. When its check fails all the same, the error carries what the
inventory keeps, the new token included. A first setup that fails takes back what it made and the cluster did not have
before, and names in its error what it could not.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import time

import httpx
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ...core.storage_tool import APP_ROOT, REPO_ROOT
from ...core.utils import utc_now
from .node_helper import (
    FORCED_COMMAND,
    HELPER_PATH,
    AptError,
    NodeHelperError,
    NodeHelperMissing,
    NodeHelperUnsupported,
    helper_from_package,
    helper_version,
    version_key,
)
from .pve_api import CONNECT_TIMEOUT_SECONDS, DEFAULT_PORT, PveApi, PveApiError, PveUnreachableError
from .ssh import DEFAULT_PORT as SSH_PORT
from .ssh import (
    NodeShell,
    SshError,
    SshHandshakeError,
    SshUnreachableError,
    normalized_key,
    generate_key_pair,
    key_fingerprint,
    public_key_line,
)

logger = logging.getLogger(__name__)

HANDSHAKE_RETRY_SECONDS = 45.0
HANDSHAKE_RETRY_PAUSE_SECONDS = 5.0

USER = "abr@pve"
ROLE = "AltaStorBackup"
# The storage that backup servers of earlier versions share. Each server now has one of its own (storage_name), since
# PVE keeps a VM's dirty bitmaps per storage: servers that shared one took each other's vzdump runs for their own.
SHARED_STORAGE = "abr"
PACKAGE = "abr-pve-backup"
# The daemons a node's API needs: without one of them no backup or restore runs there.
API_SERVICES = ("pvedaemon", "pveproxy")
SUPPORTED_MAJOR_VERSION = 9
# What backups, restores, the inventory and the checks around them need, found the smallest set on PVE 9: restores
# create VMs and edit their configuration and network, reading other users' tasks needs Sys.Audit, and the inventory
# asks the guest agents for the VMs' addresses with VM.GuestAgent.Audit.
PRIVILEGES = (
    "Datastore.AllocateSpace",
    "Datastore.Audit",
    "Pool.Audit",
    "SDN.Use",
    "Sys.Audit",
    "VM.Allocate",
    "VM.Audit",
    "VM.Backup",
    "VM.Config.CPU",
    "VM.Config.Disk",
    "VM.Config.HWType",
    "VM.Config.Memory",
    "VM.Config.Network",
    "VM.Config.Options",
    "VM.GuestAgent.Audit",
    "VM.PowerMgmt",
)
KEY_MARK = "altastor-inventory"
AUTHORIZED_KEYS = "/root/.ssh/authorized_keys"
# Where the package puts its copy of the helper, for a setup on an appliance without the package.
INSTALLED_HELPER = "/usr/lib/abr/abr-node-helper"
PACKAGE_NAME = re.compile(r"^abr-pve-backup_([0-9][A-Za-z0-9.+~-]*)_([a-z0-9]+)\.deb$")


class PveSetupError(RuntimeError):
    """A setup that could not finish. node names the node it failed on, when it failed on one; failure says what
    failed there: "package_install" when apt could not install the package, with apt's kind of failure (AptError.kind)
    in apt, "package_missing" when this appliance has no package to install, or "api_stopped" when the node's API ended
    in the install and does not start again. setup has what set_up_cluster returns when only the check of the new API
    token failed: the old token is gone by then, so the inventory has to keep the new one."""

    def __init__(
        self,
        message: str,
        *,
        node: str | None = None,
        failure: str | None = None,
        apt: str | None = None,
        setup: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.node = node
        self.failure = failure
        self.apt = apt
        self.setup = setup


Progress = Callable[[str], None]


def _say(progress: Progress | None, message: str) -> None:
    logger.info("%s", message)
    if progress is not None:
        progress(message)


# ---- names and lines -----------------------------------------------------------------------------------------------


def token_name(inventory_id: str) -> str:
    """The API token of one inventory; another inventory or server keeps its own token on the same user."""
    return "altastor-" + re.sub(r"[^A-Za-z0-9]", "", str(inventory_id))[:12]


def storage_name(inventory_id: str) -> str:
    """The storage of one inventory's backup server, abr-<the 12 characters its API token is named after>: PVE keeps the
    VMs' dirty bitmaps per storage, and the run files on the nodes carry its name."""
    return "abr-" + token_name(inventory_id).removeprefix("altastor-").lower()


def key_comment(inventory_id: str) -> str:
    return f"{KEY_MARK}:{inventory_id}"


def authorized_key_line(private_key: str, source: str, inventory_id: str) -> str:
    """The key, usable only from abr-core's address, without forwarding or a terminal, and only for the node helper,
    which sshd runs whatever the client asks for."""
    options = (f'from="{source}",' if source else "") + f'restrict,command="{FORCED_COMMAND}" '
    return options + public_key_line(private_key, key_comment(inventory_id))


def with_authorized_key(text: str, line: str, inventory_id: str) -> str:
    """authorized_keys with this inventory's line in place of any earlier one, every other line as it was."""
    kept = without_authorized_key(text, inventory_id)
    return (kept + ("\n" if kept and not kept.endswith("\n") else "") + line + "\n") if line else kept


def without_authorized_key(text: str, inventory_id: str) -> str:
    mark = key_comment(inventory_id)
    lines = [line for line in str(text or "").splitlines() if not line.rstrip().endswith(" " + mark)]
    return "\n".join(lines) + ("\n" if lines else "")


def known_host_keys(text: str) -> list[str]:
    """The keys of a known_hosts or .pub text, as "type base64"."""
    keys = []
    for line in str(text or "").splitlines():
        parts = line.split()
        for index, part in enumerate(parts[:-1]):
            if part.startswith(("ssh-", "ecdsa-")):
                key = f"{part} {parts[index + 1]}"
                if key not in keys:
                    keys.append(key)
                break
    return keys


def pve_major_version(text: str) -> int | None:
    match = re.search(r"pve-manager/(\d+)\.", str(text or ""))
    return int(match.group(1)) if match else None


# ---- the package ---------------------------------------------------------------------------------------------------


def _package_name(path: Path) -> re.Match[str]:
    match = PACKAGE_NAME.match(path.name)
    if not match:
        raise PveSetupError(
            f"{path} is not named as the abr-pve-backup package is: abr-pve-backup_<version>_<arch>.deb"
        )
    return match


def package_version(path: Path) -> str:
    return _package_name(path).group(1)


def package_architecture(path: Path) -> str:
    """The Debian architecture a package is built for, such as amd64; "all" would suit every node."""
    return _package_name(path).group(2)


def _fits(path: Path, architecture: str) -> bool:
    return package_architecture(path) in (architecture, "all")


def package_path(architecture: str | None = None) -> Path | None:
    """This appliance's abr-pve-backup package for nodes of the given Debian architecture, or of any architecture when
    none is given: each carries the same node helper. None when it has none."""
    configured = os.environ.get("ALTASTOR_PVE_PACKAGE_PATH", "").strip()
    if configured:
        path = Path(configured).expanduser()
        return path.resolve() if path.is_file() and (architecture is None or _fits(path, architecture)) else None
    # The packages of every architecture lie side by side in one folder.
    found: list[Path] = []
    for root in (APP_ROOT, REPO_ROOT):
        folder = root / "tools" / "abr-pve-backup"
        if folder.is_dir():
            found += [
                path
                for path in folder.iterdir()
                if PACKAGE_NAME.match(path.name) and path.is_file() and (architecture is None or _fits(path, architecture))
            ]
    if not found:
        return None
    # The newest by modification time: version strings do not sort as text.
    return max(found, key=lambda path: path.stat().st_mtime).resolve()


def ensure_helper(shell: NodeShell, package: Path | None) -> dict[str, Any]:
    """The helper's answer to version, after the helper in /etc/pve was replaced by the package's when that one is
    newer. One copy serves the whole cluster, so the first node to see a newer package brings it to every node."""
    helper = shell.helper
    state = helper.version()
    if package is not None:
        text = helper_from_package(package)
        if version_key(helper_version(text)) > version_key(str(state.get("helper") or "0")):
            helper.update(text)
            logger.info(
                "Replaced the node helper %s in %s by %s through %s",
                state.get("helper") or "of an unknown version",
                HELPER_PATH,
                helper_version(text),
                shell.address,
            )
            state = helper.version()
    return state


# Where the package's dependencies come from, for the failures the node's repositories cause.
_DEPENDENCIES = "Its dependencies (nbdkit, nbd-client, cifs-utils) come from the node's Debian repositories"


def install_failure(node: str, version: str, exc: NodeHelperError) -> str:
    """Why the package could not be installed on a node: what went wrong, by apt's kind of failure, and apt's own lines
    that give the cause, such as each download that failed with its address and reason."""
    failed = f"apt could not install {PACKAGE} {version} on node {node}"
    if not isinstance(exc, AptError):
        return f"{failed}: {exc}"
    if exc.kind == "repositories":
        return (
            f"{failed}, since the node could not reach its package repositories: {exc}. {_DEPENDENCIES}, which the "
            "node must reach, directly or through the proxy apt is set to use"
        )
    if exc.kind == "outdated":
        return (
            f"{failed}, since the node's package lists are older than its repositories: {exc}. Run apt-get update on "
            "the node, then the session again"
        )
    if exc.kind == "lock":
        # The node helper has apt wait 5 minutes for the lock.
        return (
            f"{failed}, since another process held dpkg's lock for 5 minutes: {exc}. Run the session again once that "
            "process has ended"
        )
    if exc.kind == "missing":
        return (
            f"{failed}, since the node's package repositories do not offer what it depends on: {exc}. "
            f"{_DEPENDENCIES}: the node needs Debian's main repository among its sources"
        )
    return f"{failed}: {exc}"


def helper_mismatch(node: str, helper: str, package: str) -> str | None:
    """What to warn of when the node helper in /etc/pve and the package on a node come from different builds, whose
    versions then differ. The helper serves every node of the cluster and is replaced only by a newer one, so one that
    another appliance of a newer build put there stays."""
    if not helper or not package or helper == package:
        return None
    if version_key(helper) > version_key(package):
        cause = (
            "AltaStor keeps a newer helper there, as another backup server with a newer build may have put it, and runs "
            "with it as it is. A backup server with that build installs its package on the node"
        )
    else:
        cause = (
            "This backup server has no newer helper to put in its place and runs with it as it is. A backup server with the "
            "package's build replaces it"
        )
    return (
        f"Node {node} has {PACKAGE} {package}, but the node helper in {HELPER_PATH}, which serves the whole cluster, "
        f"is {helper}, of another build. {cause}"
    )


def ensure_package(
    shell: NodeShell,
    node: str,
    package: Path | None,
    progress: Progress | None = None,
    warn: Progress | None = None,
) -> str:
    """Installs the package through the node helper on a node that lacks it or has an older one, with apt so that its
    dependencies come from the node's Debian repositories; returns the version the node has. A helper in /etc/pve of
    another build than that version is passed to warn."""
    state = ensure_helper(shell, package)
    version = _install_package(shell, node, package, state, progress)
    mismatch = helper_mismatch(node, str(state.get("helper") or ""), version)
    if mismatch and warn is not None:
        warn(mismatch)
    return version


def _install_package(
    shell: NodeShell, node: str, package: Path | None, state: Mapping[str, Any], progress: Progress | None
) -> str:
    # A helper older than the package's names no architecture, and ensure_helper has just replaced such a one.
    architecture = str(state.get("architecture") or "")
    offered = package
    if package is not None and architecture and not _fits(package, architecture):
        package = package_path(architecture)
    if package is None:
        if state.get("package"):
            return str(state["package"])
        if offered is not None:
            raise PveSetupError(
                f"Node {node} is {architecture}, and this backup server has no {PACKAGE} package for {architecture}: "
                f"AltaStor does not support Proxmox VE on {architecture} yet. Install {PACKAGE} on the node, or put "
                f"{PACKAGE}_<version>_{architecture}.deb on this backup server in tools/abr-pve-backup/",
                node=node,
                failure="package_missing",
            )
        raise PveSetupError(
            f"Node {node} does not have the {PACKAGE} package, and this backup server has none to install. Install "
            f"{PACKAGE} on every node, or put it on this backup server in tools/abr-pve-backup/ or at "
            "ALTASTOR_PVE_PACKAGE_PATH",
            node=node,
            failure="package_missing",
        )
    version = package_version(package)
    installed, current = shell.helper.package_status(version)
    if current and installed:
        return installed
    _say(
        progress, f"Installing {PACKAGE} {version} on node {node}" + (f" in place of {installed}" if installed else "")
    )
    try:
        now = shell.helper.install_package(package)
    except NodeHelperError as exc:
        raise PveSetupError(
            install_failure(node, version, exc),
            node=node,
            failure="package_install",
            apt=exc.kind if isinstance(exc, AptError) else None,
        ) from exc
    if now.version != version:
        raise PveSetupError(
            f"Node {node} has {PACKAGE} {now.version or 'not installed'} after installing {version}",
            node=node,
            failure="package_install",
        )
    if now.started:
        _say(
            progress,
            f"Started {' and '.join(now.started)} again on node {node}, stopped by the reload of Proxmox VE's services "
            "that follows the install",
        )
    for service in now.stopped:
        message = (
            f"{service} on node {node} stopped in the reload of Proxmox VE's services that follows the install of "
            f"{PACKAGE}, and does not start again. See journalctl -u {service} on the node, and start it with: "
            f"systemctl start {service}"
        )
        if service in API_SERVICES:
            raise PveSetupError(message, node=node, failure="api_stopped")
        _say(progress, message)
    return now.version


# ---- setup ---------------------------------------------------------------------------------------------------------


def _json(shell: NodeShell, command: Sequence[str]) -> Any:
    text = shell.run(list(command)).text
    try:
        return json.loads(text or "null")
    except ValueError as exc:
        raise PveSetupError(f"{' '.join(command)} on {shell.address} did not answer JSON: {text[:200]!r}") from exc


def _cluster(shell: NodeShell, address: str) -> tuple[str | None, list[dict[str, Any]]]:
    status = _json(shell, ["pvesh", "get", "/cluster/status", "--output-format", "json"]) or []
    cluster = next((str(item.get("name")) for item in status if item.get("type") == "cluster"), None)
    nodes = [
        {
            "name": str(item.get("name")),
            "address": str(item.get("ip") or (address if item.get("local") else "")),
            "online": bool(item.get("online", 1)),
            "local": bool(item.get("local")),
        }
        for item in status
        if item.get("type") == "node"
    ]
    if not nodes:
        raise PveSetupError(f"{address} answered without any PVE node in its cluster status")
    return cluster, sorted(nodes, key=lambda node: (not node["local"], node["name"]))


def _install_key(shell: NodeShell, line: str, inventory_id: str) -> str:
    path = shell.run(["readlink", "-f", AUTHORIZED_KEYS]).text.strip() or AUTHORIZED_KEYS
    current = (shell.read_file(path) or b"").decode()
    updated = with_authorized_key(current, line, inventory_id)
    if updated != current:
        shell.write_file(path, updated, mode=None if path.startswith("/etc/pve/") else 0o600)
    return path


def _ensure_access(shell: NodeShell, inventory_id: str, inventory_name: str, made: _Made) -> tuple[str, str]:
    """The role, the user and its ACL as AltaStor needs them, and a new token for this inventory."""
    privileges = ",".join(PRIVILEGES)
    roles = {
        str(item.get("roleid")) for item in _json(shell, ["pveum", "role", "list", "--output-format", "json"]) or []
    }
    shell.run(["pveum", "role", "modify" if ROLE in roles else "add", ROLE, "--privs", privileges])
    made.role = made.role or ROLE not in roles
    users = {
        str(item.get("userid")) for item in _json(shell, ["pveum", "user", "list", "--output-format", "json"]) or []
    }
    if USER not in users:
        shell.run(["pveum", "user", "add", USER, "--comment", "AltaStor Backup & Replication"])
        made.user = True
    shell.run(["pveum", "acl", "modify", "/", "--users", USER, "--roles", ROLE, "--propagate", "1"])
    name = token_name(inventory_id)
    tokens = _json(shell, ["pveum", "user", "token", "list", USER, "--output-format", "json"]) or []
    if any(str(item.get("tokenid")) == name for item in tokens):
        shell.run(["pveum", "user", "token", "remove", USER, name])
    made.token = True
    created = _json(
        shell,
        [
            "pveum",
            "user",
            "token",
            "add",
            USER,
            name,
            "--privsep",
            "0",
            "--comment",
            f"AltaStor inventory {inventory_name}",
            "--output-format",
            "json",
        ],
    )
    secret = str((created or {}).get("value") or "")
    if not secret:
        raise PveSetupError(f"PVE created token {USER}!{name} without telling its secret")
    return f"{USER}!{name}", secret


def _ensure_storage(shell: NodeShell, made: _Made, name: str) -> list[str]:
    """This server's storage of type abr, for backups only and on every node; returns what changed."""
    storages = {
        str(item.get("storage")): item
        for item in _json(shell, ["pvesh", "get", "/storage", "--output-format", "json"]) or []
    }
    existing = storages.get(name)
    if existing is None:
        shell.run(["pvesm", "add", "abr", name, "--content", "backup", "--prune-backups", "keep-all=1"])
        made.storage = name
        return [f"added the {name} storage"]
    if str(existing.get("type")) != "abr":
        raise PveSetupError(
            f"This cluster has a storage named {name} of type {existing.get('type')}. AltaStor needs that name for "
            "this server's storage; rename or remove the other one"
        )
    command = ["pvesm", "set", name]
    changes = []
    if str(existing.get("content") or "") != "backup":
        command += ["--content", "backup"]
        changes.append(f"the {name} storage holds backups only")
    removed = [option for option in ("nodes", "disable") if existing.get(option) not in (None, "", 0, "0")]
    if removed:
        command += ["--delete", ",".join(removed)]
        changes += [
            (f"the {name} storage is available on every node" if option == "nodes" else f"the {name} storage is enabled")
            for option in removed
        ]
    if changes:
        shell.run(command)
    return changes


def cluster_view(shell: NodeShell, known: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """The cluster's nodes, with their addresses and SSH host keys, and the API certificates to trust, as the node at
    the other end tells them from /etc/pve.

    /etc/pve is the cluster's shared file system, so a node AltaStor has pinned vouches for what it says of the others.
    A node AltaStor knows keeps its pinned keys, with any the cluster lists for it added. The node helper reads it all.

    A node that is not in a cluster has no list of members in /etc/pve/.members, so the nodes AltaStor has pinned stay.
    The helper names that node alone then, with its host keys and certificate; a helper before 1.0.29 names none.
    """
    info = shell.helper.cluster_info()
    try:
        members = json.loads(str(info.get("members") or "{}"))
    except ValueError as exc:
        raise PveSetupError(f"{shell.address} has an /etc/pve/.members that is not JSON") from exc
    nodelist = members.get("nodelist") if isinstance(members.get("nodelist"), dict) else {}
    listed_nodes = info.get("nodes") if isinstance(info.get("nodes"), dict) else {}
    pinned = {str(node.get("name")): node for node in known}
    nodes = []
    for name in sorted(nodelist) or sorted(pinned):
        entry = nodelist.get(name) if isinstance(nodelist.get(name), dict) else {}
        files = listed_nodes.get(name) if isinstance(listed_nodes.get(name), dict) else {}
        keys = [str(key) for key in pinned.get(name, {}).get("host_keys") or []]
        listed = known_host_keys(str(files.get("ssh_known_hosts") or ""))
        keys += [key for key in listed if key not in keys]
        address = str(entry.get("ip") or pinned.get(name, {}).get("address") or name)
        nodes.append({"name": name, "address": address, "host_keys": keys})
    certificates = [str(info.get("root_ca") or "")]
    if not certificates[0].strip():
        raise PveSetupError(f"{shell.address} has no cluster root CA in /etc/pve/pve-root-ca.pem")
    for node in nodes:
        files = listed_nodes.get(node["name"]) if isinstance(listed_nodes.get(node["name"]), dict) else {}
        own = str(files.get("pveproxy_ssl_pem") or "")
        if own.strip():
            certificates.append(own)
    return nodes, certificates


def _pinned_keys(address: str, host_keys: str, presented: str, extra: Sequence[str] = ()) -> list[str]:
    """Every host key the node has, from the text of its .pub files; the key it presented must be one of them."""
    keys = known_host_keys(host_keys)
    for key in extra:
        if key not in keys:
            keys.append(key)
    if normalized_key(presented) not in keys:
        raise PveSetupError(
            f"{address} presented SSH host key {key_fingerprint(presented)}, which is not one of its own host keys"
        )
    return keys


def _install_helper(shell: NodeShell, package: Path | None) -> tuple[str, bool]:
    """Writes the node helper to /etc/pve/priv through the root password's session, from this appliance's package or
    else from the one installed on the node; a newer helper there, which another appliance may have put, stays.
    Returns the version /etc/pve has, and whether it had no helper before."""
    if package is not None:
        text = helper_from_package(package)
    else:
        text = shell.read_file(INSTALLED_HELPER) or b""
        if not text:
            raise PveSetupError(
                f"{shell.address} has no {PACKAGE} package, and this backup server has none either: AltaStor needs it for "
                "its node helper. Put the package on this backup server in tools/abr-pve-backup/ or at "
                "ALTASTOR_PVE_PACKAGE_PATH"
            )
    current = shell.read_file(HELPER_PATH)
    if current and version_key(helper_version(current)) >= version_key(helper_version(text)):
        return helper_version(current), False
    shell.write_file(HELPER_PATH, text, mode=None)
    return helper_version(text), not current


def open_shell(address: str, *, progress: Progress | None = None, **options: Any) -> NodeShell:
    deadline = time.monotonic() + HANDSHAKE_RETRY_SECONDS
    while True:
        shell = NodeShell(address, **options)
        try:
            shell.connect()
        except SshHandshakeError as exc:
            if not exc.dropped or time.monotonic() + HANDSHAKE_RETRY_PAUSE_SECONDS > deadline:
                raise
            _say(
                progress,
                f"{exc}; trying again in {HANDSHAKE_RETRY_PAUSE_SECONDS:.0f} s, since sshd holds back an address that "
                "failed to log in a few times for a while",
            )
            time.sleep(HANDSHAKE_RETRY_PAUSE_SECONDS)
            continue
        return shell


def set_up_cluster(
    *,
    inventory_id: str,
    inventory_name: str,
    address: str,
    root_password: str,
    api_port: int = DEFAULT_PORT,
    ssh_port: int = SSH_PORT,
    previous: Mapping[str, Any] | None = None,
    check_new: Callable[[str | None, list[str]], None] | None = None,
    package: Path | None = None,
    progress: Progress | None = None,
) -> dict[str, Any]:
    """Sets the cluster up and returns what the inventory keeps: the "pve" metadata, the token's secret, the cluster's
    name and nodes, and warnings about nodes that could not be set up."""
    previous = previous or {}
    first_pins = [
        key
        for node in previous.get("nodes") or []
        if isinstance(node, dict) and address in (node.get("address"), node.get("name"))
        for key in node.get("host_keys") or []
    ]
    with _open_first(
        address,
        progress=progress,
        ssh_port=ssh_port,
        api_port=api_port,
        password=root_password,
        host_keys=first_pins or None,
    ) as first:
        major = pve_major_version(first.run(["pveversion"]).text)
        if major != SUPPORTED_MAJOR_VERSION:
            raise PveSetupError(
                f"{address} runs Proxmox VE {major if major else 'of an unknown version'}; "
                f"AltaStor supports Proxmox VE {SUPPORTED_MAJOR_VERSION}"
            )
        cluster, nodes = _cluster(first, address)
        if check_new is not None:
            check_new(cluster, [node["name"] for node in nodes])
        subject = f"cluster {cluster}" if cluster else f"node {nodes[0]['name']}"
        _say(progress, f"Setting up {subject} for AltaStor through {address}")

        made = _Made(ssh_port=ssh_port)
        try:
            return _set_up(
                first,
                inventory_id=inventory_id,
                inventory_name=inventory_name,
                address=address,
                api_port=api_port,
                ssh_port=ssh_port,
                cluster=cluster,
                nodes=nodes,
                previous=previous,
                package=package,
                progress=progress,
                made=made,
            )
        except BaseException as exc:
            # A setup again keeps what the inventory has used so far. A first setup that fails takes back what it made,
            # or each attempt would leave its own key and token, and an administrator who gives up on AltaStor would
            # keep its package on the nodes.
            if previous.get("token_id"):
                raise
            left = _take_back(first, inventory_id, made)
            if left and isinstance(exc, PveSetupError):
                raise PveSetupError(f"{exc}. {left}") from exc
            raise


@dataclass
class _Made:
    """What a first setup has made on the cluster so far: only what was not there before, since what was may serve
    another inventory or appliance."""

    ssh_port: int
    ssh_key: str = ""
    helper: bool = False
    key: bool = False
    # The nodes that had no package before, with their pinned host keys.
    packages: list[dict[str, Any]] = field(default_factory=list)
    # The name of the storage it added.
    storage: str = ""
    role: bool = False
    user: bool = False
    token: bool = False


def _remove_package(node: Mapping[str, Any], made: _Made) -> None:
    with open_shell(
        str(node["address"]), port=made.ssh_port, private_key=made.ssh_key, host_keys=list(node["host_keys"])
    ) as shell:
        removed, dependencies = shell.helper.remove_package()
    if removed:
        logger.info("Removed %s from node %s, with %s", PACKAGE, node["name"], ", ".join(dependencies) or "no other")


def _take_back(first: NodeShell, inventory_id: str, made: _Made) -> str:
    """Takes back what a first setup that failed has made, newest first: the packages go through the inventory's key
    before the key itself. Returns what stays, each with how to remove it, or an empty string."""
    left: list[str] = []

    def undo(what: str, remedy: str, action: Callable[[], Any]) -> None:
        try:
            action()
        except (SshError, PveSetupError) as exc:
            logger.warning("Could not take back %s after the failed setup through %s: %s", what, first.address, exc)
            left.append(f"{what} stays ({exc}); {remedy}")

    name = token_name(inventory_id)
    if made.token:
        undo(
            f"the API token {USER}!{name}",
            f"remove it with: pveum user token remove {USER} {name}",
            lambda: first.helper.remove_token(inventory_id),
        )
    for done, what, command in (
        (made.user, f"the PVE user {USER}", ["pveum", "user", "delete", USER]),
        (made.role, f"the role {ROLE}", ["pveum", "role", "delete", ROLE]),
        (bool(made.storage), f"the {made.storage} storage", ["pvesm", "remove", made.storage]),
    ):
        if done:
            undo(what, f"remove it with: {' '.join(command)}", lambda command=command: first.run(command))
    if made.packages:
        storages = _json(first, ["pvesh", "get", "/storage", "--output-format", "json"]) or []
        if any(str(item.get("type")) == "abr" for item in storages):
            # A storage that was there before, from another appliance, needs the package on every node.
            logger.info("%s stays on the nodes, since the cluster has a storage of type abr", PACKAGE)
        else:
            for node in made.packages:
                undo(
                    f"{PACKAGE} on node {node['name']}",
                    f"remove it there with: apt-get purge {PACKAGE}",
                    lambda node=node: _remove_package(node, made),
                )
    if made.key:
        undo(
            "AltaStor's SSH key in /etc/pve/priv/authorized_keys",
            f"remove its line, marked {KEY_MARK}:{inventory_id}",
            lambda: first.helper.remove_key(inventory_id),
        )
    if made.helper:
        undo(
            f"the node helper {HELPER_PATH}",
            f"remove it with: rm {HELPER_PATH}",
            lambda: first.remove_file(HELPER_PATH),
        )
    return f"The setup could not take back all it made: {'; '.join(left)}" if left else ""


class PortsUnreachableError(SshUnreachableError):
    def __init__(self, message: str, *, port: int | None, ports: list[tuple[str, int]]) -> None:
        super().__init__(message, port=port)
        self.ports = ports


API_SERVER = "pve-api-daemon"


def _api_problem(address: str, port: int) -> str | None:
    host = f"[{address}]" if ":" in address else address
    try:
        response = httpx.get(
            f"https://{host}:{port}/api2/json/version", verify=False, timeout=httpx.Timeout(CONNECT_TIMEOUT_SECONDS)
        )
    except (httpx.ConnectError, httpx.ReadError) as exc:
        detail = str(exc) or type(exc).__name__
        if "SSL" in detail or "TLS" in detail:
            return f"something answers there, but not over HTTPS ({detail}), so it is not the Proxmox VE API"
        return detail
    except httpx.TimeoutException as exc:
        detail = str(exc) or "timed out"
        if isinstance(exc, httpx.ConnectTimeout) and "handshake" not in detail:
            return detail
        return f"something takes the connection, but gives no HTTPS answer in {CONNECT_TIMEOUT_SECONDS:g} s"
    except httpx.HTTPError as exc:
        return str(exc) or type(exc).__name__
    server = response.headers.get("server", "")
    if API_SERVER in server or response.status_code == 401:
        return None
    what = f"HTTP {response.status_code}" + (f" from {server}" if server else "")
    return f"something answers there over HTTPS, but not as the Proxmox VE API ({what})"


def _open_first(address: str, *, progress: Progress | None, ssh_port: int, api_port: int, **options: Any) -> NodeShell:
    problem = _api_problem(address, api_port)
    if problem is not None:
        _refuse_closed_api(address, ssh_port, api_port, problem)
    return open_shell(address, progress=progress, port=ssh_port, **options)


def _refuse_closed_api(address: str, ssh_port: int, api_port: int, problem: str) -> None:
    try:
        socket.create_connection((address, ssh_port), timeout=CONNECT_TIMEOUT_SECONDS).close()
    except socket.gaierror:
        return
    except OSError as exc:
        raise PortsUnreachableError(
            f"SSH to {address}:{ssh_port} cannot be reached: {exc}. The Proxmox VE API on port {api_port} of "
            f"{address} does not answer either: {problem}",
            port=ssh_port,
            ports=[("ssh", ssh_port), ("api", api_port)],
        ) from exc
    raise PveUnreachableError(
        f"The Proxmox VE API on port {api_port} of {address} does not answer: {problem}; AltaStor did not sign in "
        "over SSH and nothing on the node was changed"
    )


def _check_api_answers(address: str, *, port: int, token_id: str, certificates: list[str]) -> None:
    """Checks, before the API token is replaced, that the node the new one is tried on answers itself: another node of
    the cluster would answer for its own API only. A refused token is an answer."""
    try:
        with PveApi(address, port=port, token_id=token_id, token_secret="-", trusted_certificates=certificates) as api:
            api.get("/version")
    except PveApiError as exc:
        if exc.status is None or exc.status >= 500:
            raise PveSetupError(
                f"No new API token was created, since the node at {address} does not answer any more after the setup "
                f"of the nodes: {exc}"
            ) from exc


def _set_up(
    first: NodeShell,
    *,
    inventory_id: str,
    inventory_name: str,
    address: str,
    api_port: int,
    ssh_port: int,
    cluster: str | None,
    nodes: list[dict[str, Any]],
    previous: Mapping[str, Any],
    package: Path | None,
    progress: Progress | None,
    made: _Made,
) -> dict[str, Any]:
    previous_nodes = {str(node.get("name")): node for node in previous.get("nodes") or [] if isinstance(node, dict)}
    warnings: list[str] = []
    ssh_key = str(previous.get("ssh_key") or "") or generate_key_pair("")[0]
    made.ssh_key = ssh_key
    source = (first.run('printf %s "$SSH_CLIENT"').text.split() or [""])[0]
    helper, made.helper = _install_helper(first, package)
    _say(progress, f"Wrote AltaStor's node helper {helper} to {HELPER_PATH}")
    made.key = True
    path = _install_key(first, authorized_key_line(ssh_key, source, inventory_id), inventory_id)
    _say(progress, f"Installed AltaStor's SSH key for root in {path}, usable from {source or 'any address'}")

    certificates = [(first.read_file("/etc/pve/pve-root-ca.pem") or b"").decode()]
    for node in nodes:
        node["host_keys"] = list(previous_nodes.get(node["name"], {}).get("host_keys") or [])
        own = (first.read_file(f"/etc/pve/nodes/{node['name']}/pveproxy-ssl.pem") or b"").decode()
        if own.strip():
            certificates.append(own)
        for key in known_host_keys((first.read_file(f"/etc/pve/nodes/{node['name']}/ssh_known_hosts") or b"").decode()):
            if key not in node["host_keys"]:
                node["host_keys"].append(key)
    if not certificates[0].strip():
        raise PveSetupError(f"{address} has no cluster root CA in /etc/pve/pve-root-ca.pem")
    own_keys = first.run("cat /etc/ssh/ssh_host_*_key.pub", check=False).text
    nodes[0]["host_keys"] = _pinned_keys(address, own_keys, first.host_key, nodes[0]["host_keys"])

    versions: dict[str, str] = {}
    for node in nodes:
        if not node["online"]:
            warnings.append(f"Node {node['name']} is offline; AltaStor installs {PACKAGE} there when it is back")
            continue
        try:
            with open_shell(
                node["address"], progress=progress, port=ssh_port, private_key=ssh_key, host_keys=node["host_keys"]
            ) as shell:
                if not node["local"]:
                    own_keys = str(shell.helper.cluster_info().get("host_keys") or "")
                    node["host_keys"] = _pinned_keys(node["address"], own_keys, shell.host_key, node["host_keys"])
                # Before the install, which may fail half done.
                if not shell.helper.version().get("package"):
                    made.packages.append(node)
                versions[node["name"]] = ensure_package(shell, node["name"], package, progress, warnings.append)
        except SshError as exc:
            raise PveSetupError(f"Node {node['name']} at {node['address']}: {exc}", node=node["name"]) from exc
    storage = storage_name(inventory_id)
    for change in _ensure_storage(first, made, storage):
        _say(progress, f"Changed: {change}")

    addresses = [address] + [node["address"] for node in nodes if node["address"] and node["address"] != address]
    _check_api_answers(address, port=api_port, token_id=f"{USER}!{token_name(inventory_id)}", certificates=certificates)
    token_id, token_secret = _ensure_access(first, inventory_id, inventory_name, made)
    _say(progress, f"Created API token {token_id} with role {ROLE} on /")
    result = {
        "pve": {
            "token_id": token_id,
            "ssh_key": ssh_key,
            "ssh_port": ssh_port,
            "key_source": source,
            "nodes": [
                {"name": node["name"], "address": node["address"], "host_keys": node["host_keys"]} for node in nodes
            ],
            "certificates": certificates,
            "storage": storage,
            "package_versions": versions,
            "set_up_at": utc_now(),
        },
        "token": token_secret,
        "cluster_name": cluster,
        "nodes": [node["name"] for node in nodes],
        "warnings": warnings,
    }
    try:
        with PveApi(
            addresses, port=api_port, token_id=token_id, token_secret=token_secret, trusted_certificates=certificates
        ) as api:
            api.get(f"/nodes/{nodes[0]['name']}/storage/{storage}/status")
    except PveApiError as exc:
        # A first setup is taken back, the new token included.
        kept = result if previous.get("token_id") else None
        raise PveSetupError(f"The check of the new API token failed: {exc}", setup=kept) from exc
    return result


def restrict_key(shell: NodeShell, *, ssh_key: str, source: str, inventory_id: str, package: Path | None) -> bool:
    """Moves an inventory that was set up before the node helper onto it, through its own key, which still runs any
    command: writes the helper to /etc/pve/priv and gives the key the helper as its forced command. Returns whether it
    did; a key the helper runs as its forced command already is left as it is."""
    try:
        if shell.helper.version().get("restricted"):
            return False
    except NodeHelperMissing:
        pass
    _install_helper(shell, package)
    _install_key(shell, authorized_key_line(ssh_key, source, inventory_id), inventory_id)
    return True


def tear_down(shell: NodeShell, inventory_id: str, storage: str = SHARED_STORAGE) -> list[str]:
    """Removes what one inventory alone used, through the node helper: its storage, its API token and its SSH key. The
    user, the role, the package, the helper and the shared storage stay for other inventories and servers; returns
    what was removed."""
    removed = []
    if storage != SHARED_STORAGE:
        try:
            if shell.helper.remove_storage(storage):
                removed.append(f"storage {storage}")
        except NodeHelperUnsupported:
            logger.warning("The node helper on %s is too old to remove the storage %s", shell.address, storage)
    if shell.helper.remove_token(inventory_id):
        removed.append(f"API token {USER}!{token_name(inventory_id)}")
    # The key is removed last: the connection that removes it uses it.
    if shell.helper.remove_key(inventory_id):
        removed.append("SSH key in /etc/pve/priv/authorized_keys")
    return removed
