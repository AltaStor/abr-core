# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""abr-vhdx-tool, the data mover for Hyper-V disks.

The Windows counterpart of abr-vmdk-tool (the abr-vhdx-tools repository): the
same commands, options and ``--json`` results, and the same repository format.
It runs on the Hyper-V host itself, where it opens a checkpoint's disk through
the Windows virtual disk service, so the backup server starts it there over
WinRM (HyperVNode.run_disk_tool) and copies it to each host when it is missing
or out of date.

Both sides have to reach the repository: the tool on the host writes and reads
the disks, and the backup server keeps the manifests, merges chains, applies
retention and verifies with abr-vmdk-tool. Both reach an S3 repository. An SMB
repository is a share the appliance mounts at its path: its server and share
name the UNC path the hosts use for the same folder. A local repository is a
folder of the appliance alone, which the hosts cannot reach.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from ...core.credential_encryption import decrypt_secret, is_encrypted
from ...core.share_accounts import hosts_account, missing_hosts_account
from ...core.storage_tool import (
    APP_ROOT,
    INDEX_DIGEST_OPTION,
    READ_THREADS_OPTION,
    REPO_ROOT,
    RETENTION_TILL_OPTION,
    chain_read_args,
    disk_tool_storage_args,
    index_digest_args,
    is_s3_repository,
)

TOOL_NAME = "abr-vhdx-tool.exe"
TOOL_NAME_LABEL = "abr-vhdx-tool"
SLOWEST_BYTES_PER_SECOND = 1 << 20
HOST_ARCHITECTURE = "x64"
DEFAULT_REMOTE_TOOL_PATH = r"C:\Program Files\AltaStor\abr-vhdx-tool.exe"
DEFAULT_REMOTE_WORK_DIR = r"C:\ProgramData\AltaStor\abr-hyperv"

# The tool's S3 client asks the EC2 instance metadata service for a region and credentials when it starts.
# A Hyper-V host has no such service, and the connection attempt takes 21 s to give up, in every run of the tool.
# The keys of the repository are all the client needs, so the question is switched off.
S3_ENVIRONMENT = {"AWS_EC2_METADATA_DISABLED": "true"}

HYPERV_REPOSITORY_MESSAGE = (
    "Hyper-V disks are written and read by abr-vhdx-tool on the Hyper-V host, which reaches S3 "
    "and SMB repositories only, not a folder of the backup server. Use an S3 repository, or an SMB "
    "repository (abr repo add --type smb --path --server --share)"
)

_PROGRESS_LINE = re.compile(r"^\s*(\d{1,3})%\s*$")
_ALLOCATION_LINE = re.compile(r"^Allocating '.*': (\d{1,3})% done$")
# What the tool says when it cannot take an incremental against the given RCT
# id (vhdx_disk.cpp, collectChanges). It refuses before anything is written,
# so the run can start over as a full backup.
_CHANGE_TRACKING_LOST = re.compile(
    r"resilient change tracking|failed to query what changed|start a new chain", re.IGNORECASE
)


class VhdxToolError(RuntimeError):
    pass


def local_tool_path() -> Path | None:
    """The appliance's copy of abr-vhdx-tool.exe, which is deployed to the
    hosts; None when there is none, and the hosts must have it already."""
    configured = os.environ.get("ALTASTOR_VHDX_TOOL_PATH", "").strip()
    candidates = [Path(configured).expanduser()] if configured else []
    for root in (APP_ROOT, REPO_ROOT):
        folder = root / "tools" / "abr-vhdx-tool"
        candidates += [folder / HOST_ARCHITECTURE / TOOL_NAME, folder / TOOL_NAME]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def remote_tool_path() -> str:
    """Where the tool lives on every Hyper-V host."""
    return os.environ.get("ALTASTOR_HYPERV_TOOL_PATH", "").strip() or DEFAULT_REMOTE_TOOL_PATH


_hashes: dict[tuple[str, int, int], str] = {}


def file_sha256(path: Path) -> str:
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    if key not in _hashes:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        _hashes[key] = digest.hexdigest().upper()
    return _hashes[key]


_tool_mentions: dict[tuple[str, int, int, str], bool] = {}
_RESTORES_CHAINS_TEXT = "restore takes either --name or --source-names"
_STDIN_ACCESS_KEY_TEXT = "source-access-key="
_BLOCK_SIZE_TEXT = "--block-size BYTES"
_FIXED_DISK_TEXT = "Create the target as a fixed disk"

# The block sizes a VHDX can have: a power of two in this range.
VHDX_MIN_BLOCK_SIZE = 1 << 20
VHDX_MAX_BLOCK_SIZE = 256 << 20


def _local_tool_mentions(text: str) -> bool:
    tool = local_tool_path()
    if tool is None:
        return False
    stat = tool.stat()
    key = (str(tool), stat.st_size, stat.st_mtime_ns, text)
    if key not in _tool_mentions:
        needle = text.encode("ascii")
        found = False
        tail = b""
        with open(tool, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                if needle in tail + block:
                    found = True
                    break
                tail = block[-len(needle):]
        _tool_mentions[key] = found
    return _tool_mentions[key]


def supports_retention_till() -> bool:
    return _local_tool_mentions(RETENTION_TILL_OPTION)


def restores_chains() -> bool:
    return _local_tool_mentions(_RESTORES_CHAINS_TEXT)


def takes_access_keys_on_stdin() -> bool:
    """Whether the tool this server deploys reads the S3 access keys from its standard input."""
    return _local_tool_mentions(_STDIN_ACCESS_KEY_TEXT)


def takes_block_size() -> bool:
    """Whether the tool this server deploys gives a disk it creates a block size."""
    return _local_tool_mentions(_BLOCK_SIZE_TEXT)


def creates_fixed_disks() -> bool:
    """Whether the tool this server deploys can create its restore target as a fixed disk."""
    return _local_tool_mentions(_FIXED_DISK_TEXT)


def vhdx_block_size(value: Any) -> int:
    """The block size to give a new VHDX: the source disk's when a VHDX can have it, else 0 for the default."""
    try:
        size = int(value or 0)
    except (TypeError, ValueError):
        return 0
    valid = VHDX_MIN_BLOCK_SIZE <= size <= VHDX_MAX_BLOCK_SIZE and size & (size - 1) == 0
    return size if valid else 0


def created_disk_layout(provisioning: str, block_size: Any) -> tuple[list[str], bool]:
    """How the tool lays out a disk that a restore creates: its options, and whether the disk needs converting after.

    A fixed disk is created as one when the tool can do that. With an older tool it is restored as a dynamic disk
    and converted on the host. A dynamic disk gets the block size of its source, so that it takes no more room.
    """
    if provisioning == "fixed":
        return (["--fixed"], False) if creates_fixed_disks() else ([], True)
    size = vhdx_block_size(block_size) if takes_block_size() else 0
    return (["--block-size", str(size)] if size else []), False


def chain_read_invocation(repository: dict[str, Any]) -> list[str]:
    """How the tool reads a chain from the repository, for a tool that takes --read-threads."""
    return chain_read_args(repository, supported=_local_tool_mentions(READ_THREADS_OPTION))


def index_digest_invocation(layer: dict[str, Any]) -> list[str]:
    """The digests of the indexes a run restores from, one backup or a whole chain, for a tool that compares them."""
    digests = layer.get("index_digests") or [layer.get("index_digest")]
    return index_digest_args(digests, supported=_local_tool_mentions(INDEX_DIGEST_OPTION))


def remote_work_dir() -> str:
    return (os.environ.get("ALTASTOR_HYPERV_WORK_DIR", "").strip() or DEFAULT_REMOTE_WORK_DIR).rstrip("\\")


@dataclass(frozen=True)
class HostBundle:
    bundle_id: str
    files: tuple[tuple[str, Path, str], ...]
    has_tool: bool

    def folder(self, root: str) -> str:
        return root.rstrip("\\") + "\\" + self.bundle_id


def host_bundle(script_dir: Path) -> HostBundle:
    files = [(f"scripts\\{path.name}", path, file_sha256(path)) for path in sorted(script_dir.glob("*.ps1"))]
    tool = local_tool_path()
    if tool is not None:
        files.append((TOOL_NAME, tool, file_sha256(tool)))
    files.sort(key=lambda item: item[0].lower())
    manifest = "".join(f"{name}\t{digest}\n" for name, _path, digest in files)
    return HostBundle(
        bundle_id=hashlib.sha256(manifest.encode("utf-8")).hexdigest(),
        files=tuple(files),
        has_tool=tool is not None,
    )


def _is_smb_repository(repository: dict[str, Any] | None) -> bool:
    return isinstance(repository, dict) and str(repository.get("type") or "").strip().lower() == "smb"


def _repository_field(repository: dict[str, Any], name: str) -> str:
    metadata = repository.get("metadata") if isinstance(repository.get("metadata"), dict) else {}
    return str(repository.get(name) or metadata.get(name) or "")


def windows_share(repository: dict[str, Any] | None) -> str | None:
    r"""The UNC path Hyper-V hosts reach an SMB repository's folder by,
    \\server\share[\folder], from its server and share; None without them."""
    if not _is_smb_repository(repository):
        return None
    server = _repository_field(repository, "server").strip().strip("\\/")
    share = _repository_field(repository, "share").strip().replace("/", "\\").strip("\\")
    if not server or not share:
        return None
    return f"\\\\{server}\\{share}"


SHARES_SERVER_NAME_ENV = "ABR_SHARES_SERVER_NAME"
SHARE_SERVER_NAME_PATTERN = re.compile(r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*")


def configured_share_server() -> str | None:
    value = os.environ.get(SHARES_SERVER_NAME_ENV, "").strip()
    if not value:
        return None
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        pass
    if SHARE_SERVER_NAME_PATTERN.fullmatch(value):
        return value
    raise VhdxToolError(
        f"{SHARES_SERVER_NAME_ENV} is set to {value!r}, which is not a host name or an address. Set it to a name every "
        "Hyper-V host and this server resolve, or leave it empty to give the hosts this server's address"
    )


def appliance_address_toward(host: str) -> str:
    try:
        family, kind, proto, _name, address = socket.getaddrinfo(host, 445, type=socket.SOCK_DGRAM)[0]
        with socket.socket(family, kind, proto) as probe:
            probe.connect(address)
            return str(probe.getsockname()[0])
    except OSError as exc:
        raise VhdxToolError(
            f"This backup server has no route to Hyper-V host {host}, so it cannot tell the host where its share is: {exc}"
        ) from exc


def for_hyperv_host(repository: dict[str, Any] | None, host: str) -> dict[str, Any] | None:
    metadata = repository.get("metadata") if isinstance(repository, dict) and isinstance(repository.get("metadata"), dict) else {}
    if not metadata.get("support_hyperv"):
        return repository
    address = configured_share_server() or appliance_address_toward(host)
    return {**repository, "server": address, "metadata": {**metadata, "server": address}}


def ensure_hyperv_repository(repository: dict[str, Any] | None) -> None:
    if not is_s3_repository(repository) and windows_share(repository) is None:
        raise VhdxToolError(HYPERV_REPOSITORY_MESSAGE)


def ensure_hosts_account(repository: dict[str, Any] | None) -> None:
    """The hosts open an SMB repository's share only with an account of the repository's own."""
    problem = missing_hosts_account(repository)
    if problem:
        raise VhdxToolError(problem)


def _share_invocation(
    repository: dict[str, Any], *, abr_path: str | None, create_folder: bool
) -> tuple[list[str], dict[str, str]]:
    """An SMB repository's folder as the hosts see it: the same place under
    its share, which run_tool.ps1 opens with the account the repository
    gives the hosts (a WinRM session has no network credentials of its own):
    the host account in lock mode, otherwise its one account."""
    share = windows_share(repository) or ""
    root = Path(str(repository.get("path") or "")).expanduser().resolve()
    target = Path(abr_path).expanduser().resolve() if abr_path else root
    try:
        relative = target.relative_to(root)
    except ValueError:
        raise VhdxToolError(
            f"{target} is outside the folder of repository {repository.get('name')} ({root}), "
            f"which is all the hosts reach through {share}"
        ) from None
    folder = "\\".join([share, *relative.parts])
    args = ["--mode", "file", "--folder", folder]
    if create_folder:
        args.append("--create-folder")
    server, share_name = share.lstrip("\\").split("\\")[:2]
    env = {"ABR_SMB_SHARE": f"\\\\{server}\\{share_name}"}
    ensure_hosts_account(repository)
    username, stored_password = hosts_account(repository)
    password = decrypt_secret(stored_password)
    if is_encrypted(password):
        raise VhdxToolError(
            f"The stored password of {username}, the account the hosts open the share of repository "
            f"{repository.get('name')} with, cannot be decrypted with this backup server's credential key"
        )
    env["ABR_SMB_USER"] = username
    env["ABR_SMB_PASSWORD"] = str(password or "")
    return args, env


def storage_invocation(
    repository: dict[str, Any], *, abr_path: str | None, create_folder: bool = False
) -> tuple[list[str], dict[str, str]]:
    """The tool's storage options for a repository, and the environment that
    carries its credentials."""
    ensure_hyperv_repository(repository)
    if not is_s3_repository(repository):
        return _share_invocation(repository, abr_path=abr_path, create_folder=create_folder)
    return disk_tool_storage_args(repository, abr_path=abr_path, create_folder=create_folder), dict(S3_ENVIRONMENT)


def progress_percent(line: str) -> int | None:
    match = _PROGRESS_LINE.match(line)
    return int(match.group(1)) if match else None


def allocation_percent(line: str) -> int | None:
    """How far Windows is with filling a new fixed disk with zeros, from the line the tool prints meanwhile."""
    match = _ALLOCATION_LINE.match(line.strip())
    return min(100, int(match.group(1))) if match else None


def progress_timeout_seconds(base_timeout_seconds: int, capacity_bytes: int) -> int:
    """How long the tool may report nothing new. Its only sign of life is a line for each percent.

    A percent of a large disk takes a slow storage long, so the time grows with the disk, at 1 MB/s.
    """
    return max(base_timeout_seconds, int(capacity_bytes / 100 / SLOWEST_BYTES_PER_SECOND))


def stalled_message(node: str, idle_seconds: int, percent: int | None) -> str:
    done = f" with the disk {percent}% done" if percent is not None else ""
    return f"{TOOL_NAME_LABEL} on {node} made no progress for {idle_seconds} s{done}, so it was stopped"


def stalled_advice(node: str, repository_label: str) -> str:
    return (
        f"Check repository {repository_label}, the network between it and {node}, and the storage of the VM. If they are "
        "only slow, raise BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS"
    )


def parse_result(lines: Iterable[str]) -> dict[str, Any] | None:
    """The ``--json`` document the tool ends with: everything from the first
    line that opens it."""
    collected: list[str] = []
    for line in lines:
        if not collected and not line.lstrip().startswith("{"):
            continue
        collected.append(line)
    if not collected:
        return None
    try:
        parsed = json.loads("\n".join(collected))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


FAILURE_DETAIL_LINES = 5


def _tool_error(result: dict[str, Any] | None, lines: list[str], exit_code: int | None) -> str:
    if result and result.get("error"):
        return str(result["error"])
    errors = [line.strip() for line in lines if line.strip().startswith("Error:")]
    if errors:
        return "; ".join(error[len("Error:"):].strip() for error in errors)
    return f"exit code {exit_code}"


def ended_unexpectedly(result: dict[str, Any] | None, lines: Iterable[str], exit_code: int | None) -> bool:
    if result is not None or exit_code in (0, None):
        return False
    return not any(str(line).strip().startswith("Error:") for line in lines)


def unexpected_end_message(node: str, exit_code: int, lines: Iterable[str], action: str) -> str:
    code = f"exit code {exit_code}"
    if abs(int(exit_code)) > 0xFFFF:
        code += f", 0x{int(exit_code) & 0xFFFFFFFF:08X}"
    last = next(
        (
            text
            for text in (str(line).strip() for line in reversed(list(lines)))
            if text and not text.startswith("ABR_TOOL_EXIT=") and progress_percent(text) is None
        ),
        "",
    )
    return f"{TOOL_NAME_LABEL} on {node} ended unexpectedly ({code}) while {action}" + (
        f". Its last output: {last}" if last else ". It printed nothing"
    )


def failure_message(result: dict[str, Any] | None, lines: Iterable[str], exit_code: int | None) -> str:
    lines = list(lines)
    error = _tool_error(result, lines, exit_code)
    details: list[str] = []
    for line in lines:
        text = line.strip()
        if text.startswith("{"):
            break
        if text.startswith("Error:"):
            text = text[len("Error:"):].strip()
        if text and text not in error and text not in details:
            details.append(text)
    return "; ".join([*details[-FAILURE_DETAIL_LINES:], error])


def change_tracking_lost(result: dict[str, Any] | None, lines: Iterable[str], exit_code: int | None) -> bool:
    return bool(_CHANGE_TRACKING_LOST.search(_tool_error(result, list(lines), exit_code)))
