# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""abr-node-helper, the only command AltaStor's SSH key runs on a Proxmox VE node.

The setup writes the helper to /etc/pve/priv, PVE's cluster file system, so that every node has it at once, also nodes
without the abr-pve-backup package and nodes that join the cluster later, and puts the key into root's shared
authorized_keys with the helper as its forced command. Everything abr-core does on a node after the setup goes
through it: run and result files, a run's secrets, the check of its repository, the package, the cluster's members
and certificates, and the removal of an inventory's token and key. The helper comes inside the abr-pve-backup package
abr-core installs, and abr-core replaces the copy in /etc/pve when the package brings a newer one.

A command reaches the helper the same way with the key and with the root password during the setup: as the command
line `/usr/bin/perl -T /etc/pve/priv/abr-node-helper <command> <arguments>`. Under the key's forced command sshd runs
the helper whatever the line says, and the helper reads its request from the line.
"""

from __future__ import annotations

import io
import json
import lzma
import re
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

import paramiko

from .ssh import CommandResult, NodeShell, SshError, SshUnreachableError, quote_command

HELPER_PATH = "/etc/pve/priv/abr-node-helper"
HELPER_COMMAND = ["/usr/bin/perl", "-T", HELPER_PATH]
FORCED_COMMAND = " ".join(HELPER_COMMAND)

# Where the package carries the helper.
PACKAGE_MEMBER = "usr/lib/abr/abr-node-helper"

INSTALL_TIMEOUT_SECONDS = 900
# apt waits a minute for dpkg's lock before it removes the package.
REMOVE_TIMEOUT_SECONDS = 300
# A repair waits for a guest agent that still runs a freeze hook, and for QEMU to tear down a backup's snapshot access.
CLEAN_BACKUP_TIMEOUT_SECONDS = 600
READY_TIMEOUT_SECONDS = 30
# The check of a repository gives up after 90 s on the node, and a stopped mount may take a few seconds more to end.
CHECK_REPOSITORY_TIMEOUT_SECONDS = 150
POLL_SECONDS = 0.05
# A node's configuration stream: the cluster part is at most 320 MiB of files and the tar adds little to them.
COLLECT_TIMEOUT_SECONDS = 300
COLLECT_LIMIT_BYTES = 400 << 20

_VERSION = re.compile(rb"^our \$VERSION = '([0-9][A-Za-z0-9.+~-]*)';$", re.MULTILINE)
_DEB_VERSION = re.compile(r"^[0-9][A-Za-z0-9.+~-]*$")


class NodeHelperError(SshError):
    pass


@dataclass(frozen=True)
class InstalledPackage:
    """A package install's outcome: the version the node has, and which of PVE's daemons ended when the install had them
    reloaded, those the helper started again and those that do not start."""

    version: str
    started: tuple[str, ...] = ()
    stopped: tuple[str, ...] = ()


class NodeHelperMissing(NodeHelperError):
    """The node has no helper in /etc/pve/priv: the cluster was set up before abr-core used it."""


class NodeHelperUnsupported(NodeHelperError):
    """The node's helper is older than a command abr-core asked for."""


class AptError(NodeHelperError):
    """apt could not install the package. kind says why, as apt_failure tells it, and the message holds apt's lines
    that give the cause."""

    def __init__(self, kind: str, cause: str) -> None:
        super().__init__(cause)
        self.kind = kind


# apt's advice after the lines that say what failed; it names no cause.
_APT_ADVICE = (
    "Unable to fetch some archives, maybe run apt-get update or try with --fix-missing?",
    "Unable to correct problems, you have held broken packages.",
)
# How many of apt's lines a cause keeps, such as the downloads that failed.
_APT_CAUSE_LINES = 3


def apt_failure(text: str) -> AptError | None:
    """Why apt failed, from what it wrote, or None when it wrote no error. The kind is one of:

    - repositories: the node could not download from its package repositories; the cause is each "Failed to fetch"
      line, with the address and apt's reason;
    - outdated: a repository answered 404 Not Found, as when the node's package lists are older than the repository;
    - lock: another process held dpkg's lock longer than apt waited; the cause names the process;
    - missing: the node's repositories do not offer a package it needs; the cause is apt's line per package;
    - other: anything else, with dpkg's errors and every error apt gave.
    """
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("E:")]
    if not errors:
        return None
    # apt ends a failed download with a colon, after which it gives no more detail.
    fetches = [line.rstrip(":").rstrip() for line in errors if line.startswith("E: Failed to fetch ")]
    # apt names the package on its first unmet dependency only, and lists the others below it.
    unmet = [line.strip() for line in lines if re.match(r"\s+(?:\S+ : )?(?:Pre)?Depends: ", line)]
    if fetches and all(re.search(r"\s404\s", line) for line in fetches):
        kind, cause = "outdated", fetches
    elif fetches or any(_APT_ADVICE[0] in line or "Temporary failure resolving" in line for line in errors):
        kind, cause = "repositories", fetches
    elif any("Could not get lock" in line or "Unable to acquire the dpkg frontend lock" in line for line in errors):
        kind, cause = "lock", [line for line in errors if "Could not get lock" in line]
    elif unmet or any("Unable to locate package" in line or "has no installation candidate" in line for line in errors):
        kind, cause = "missing", [line for line in errors if not line.endswith(_APT_ADVICE)] + unmet
    else:
        kind, cause = "other", [line for line in lines if line.startswith("dpkg: error")]
        cause += [line for line in errors if not line.endswith(_APT_ADVICE)]
    cause = cause or [line for line in errors if not line.endswith(_APT_ADVICE)] or errors
    more = len(cause) - _APT_CAUSE_LINES
    return AptError(kind, "; ".join(cause[:_APT_CAUSE_LINES]) + (f"; and {more} more like these" if more > 0 else ""))


# The helper of the package file last asked for, by the file's path, modification time and size.
_FROM_PACKAGE: dict[tuple[str, int, int], bytes] = {}
_FROM_PACKAGE_LOCK = threading.Lock()


def helper_from_package(package: Path) -> bytes:
    """The helper inside an abr-pve-backup package, taken out once per package file: every backup and restore asks
    for it, and its xz archive takes about 0.1 s to unpack."""
    stat = package.stat()
    key = (str(package.resolve()), stat.st_mtime_ns, stat.st_size)
    with _FROM_PACKAGE_LOCK:
        if key in _FROM_PACKAGE:
            return _FROM_PACKAGE[key]
    text = _helper_in(package)
    with _FROM_PACKAGE_LOCK:
        _FROM_PACKAGE.clear()
        _FROM_PACKAGE[key] = text
    return text


def _helper_in(package: Path) -> bytes:
    """The helper inside an abr-pve-backup package: a Debian package is an ar archive whose data.tar.xz holds it."""
    data = package.read_bytes()
    if not data.startswith(b"!<arch>\n"):
        raise NodeHelperError(f"{package} is not a Debian package")
    offset = 8
    while offset + 60 <= len(data):
        header = data[offset : offset + 60]
        name = header[:16].decode("ascii", "replace").strip().rstrip("/")
        size = int(header[48:58].decode("ascii").strip() or "0")
        member = data[offset + 60 : offset + 60 + size]
        offset += 60 + size + (size % 2)
        if name != "data.tar.xz":
            continue
        with tarfile.open(fileobj=io.BytesIO(lzma.decompress(member)), mode="r:") as archive:
            for entry in archive.getmembers():
                if entry.isfile() and entry.name.lstrip("./") == PACKAGE_MEMBER:
                    extracted = archive.extractfile(entry)
                    if extracted is not None:
                        return extracted.read()
        break
    raise NodeHelperError(f"{package} does not carry {PACKAGE_MEMBER}")


def helper_version(text: bytes) -> str:
    match = _VERSION.search(text)
    if not match:
        raise NodeHelperError("The node helper names no version")
    return match.group(1).decode()


def version_key(version: str) -> tuple:
    """A version as its numbers and words, for comparing the helper's versions, which are plain dotted numbers."""
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"[.+~-]", version))


class SecretsOffer:
    """A run's secrets, which the helper keeps in memory on the node until the run's task takes them. The offer does not
    depend on the SSH channel: once that is closed or lost, as by a restart of this server, the helper keeps the secrets
    only while the run's task runs on the node, so a task that waits for vzdump's lock still gets them."""

    def __init__(self, channel: paramiko.Channel, address: str, base: str) -> None:
        self._channel = channel
        self._address = address
        self._base = base
        self._buffer = b""
        self.state = "ready"

    def _line(self, timeout: float) -> str | None:
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buffer:
            if self._channel.recv_ready():
                chunk = self._channel.recv(4096)
                if not chunk:
                    return None
                self._buffer += chunk
            elif self._channel.exit_status_ready() or self._channel.closed:
                if not self._channel.recv_ready():
                    return None
            elif time.monotonic() > deadline:
                return None
            else:
                time.sleep(POLL_SECONDS)
        line, self._buffer = self._buffer.split(b"\n", 1)
        return line.decode(errors="replace")

    def wait_ready(self, timeout: float = READY_TIMEOUT_SECONDS) -> None:
        line = self._line(timeout)
        state = _state(line)
        if state != "ready":
            error = b""
            while self._channel.recv_stderr_ready():
                error += self._channel.recv_stderr(65536)
            self.close()
            reason = error.decode(errors="replace").strip() or (f"it answered {line!r}" if line else "no answer")
            raise NodeHelperError(f"The node helper on {self._address} could not keep the secrets of {self._base}: "
                                  f"{reason}")

    def poll(self) -> str:
        """The offer's state: ready while the task has not taken the secrets, then handed, gone or expired."""
        if self.state == "ready":
            line = self._line(0)
            if line is not None:
                self.state = _state(line) or "unknown"
            elif self._channel.closed or self._channel.exit_status_ready():
                self.state = "gone"
        return self.state

    def close(self) -> None:
        self._channel.close()


def _state(line: str | None) -> str | None:
    try:
        answer = json.loads(line or "")
    except ValueError:
        return None
    return str(answer.get("state")) if isinstance(answer, dict) and answer.get("state") else None


class NodeHelper:
    """The helper on one node, reached through an SSH connection to it."""

    def __init__(self, shell: NodeShell) -> None:
        self.shell = shell

    @property
    def address(self) -> str:
        return self.shell.address

    def call(
        self, command: str, *arguments: str, input: bytes | str | None = None, timeout: float | None = None,
        check: bool = True,
    ) -> CommandResult:
        options: dict[str, Any] = {"input": input, "check": False}
        if timeout is not None:
            options["timeout"] = timeout
        result = self.shell.run([*HELPER_COMMAND, command, *arguments], **options)
        if result.status == 2 and "Can't open perl script" in result.error_text:
            raise NodeHelperMissing(
                f"{self.address} has no AltaStor node helper in {HELPER_PATH}: the cluster was set up before AltaStor "
                "used one. Run inventory rescan, or set the cluster up again with inventory edit and the root password"
            )
        if check and result.status != 0:
            raise self.failure(command, result)
        return result

    def failure(self, command: str, result: CommandResult) -> NodeHelperError:
        """The helper's own reason for a request it refused, with exit code 2, or could not carry out."""
        lines = [line.removeprefix("abr-node-helper: ") for line in result.error_text.splitlines() if line.strip()]
        reason = lines[-1] if lines else f"exit code {result.status}"
        verb = "refused" if result.status == 2 else "could not carry out"
        return NodeHelperError(f"The node helper on {self.address} {verb} {command}: {reason}")

    def answer(self, command: str, *arguments: str, **options: Any) -> dict[str, Any]:
        result = self.call(command, *arguments, **options)
        try:
            answer = json.loads(result.text or "null")
        except ValueError as exc:
            raise NodeHelperError(f"The node helper on {self.address} answered {command} with {result.text[:200]!r}") from exc
        if not isinstance(answer, dict):
            raise NodeHelperError(f"The node helper on {self.address} answered {command} with {result.text[:200]!r}")
        return answer

    # ---- the helper and the package ---------------------------------------------------------------------------------

    def version(self) -> dict[str, Any]:
        """The helper's version, the installed package's, and whether it runs as the key's forced command: a key
        from before the helper runs it as an ordinary command."""
        return self.answer("version")

    def update(self, text: bytes) -> str:
        """Replaces the helper in /etc/pve with text, which must run before it takes the old one's place."""
        return str(self.answer("update-helper", input=text).get("helper") or "")

    def package_status(self, version: str) -> tuple[str | None, bool]:
        """The installed package's version, and whether it is version or newer."""
        if not _DEB_VERSION.match(version):
            raise NodeHelperError(f"{version!r} is not a package version")
        answer = self.answer("package-status", version)
        return (str(answer["installed"]) if answer.get("installed") else None), bool(answer.get("current"))

    def install_package(self, package: Path) -> InstalledPackage:
        """Installs the package with apt on the node, which takes its dependencies from the node's repositories."""
        result = self.call("install-package", input=package.read_bytes(), timeout=INSTALL_TIMEOUT_SECONDS, check=False)
        if result.status != 0:
            # apt's own errors say more than the helper's last line, which only gives apt's exit code.
            raise apt_failure(result.error_text) or self.failure("install-package", result)
        try:
            answer = json.loads(result.text)
            return InstalledPackage(
                version=str(answer.get("installed") or ""),
                started=tuple(str(name) for name in answer.get("started_services") or []),
                stopped=tuple(str(name) for name in answer.get("stopped_services") or []),
            )
        except (ValueError, AttributeError) as exc:
            raise NodeHelperError(f"The node helper on {self.address} answered {result.text[:200]!r}") from exc

    def remove_package(self) -> tuple[bool, list[str]]:
        """Takes back the package a failed setup installed, with the dependencies apt brought in for it alone. Returns
        whether the node had it, and the dependencies removed with it."""
        result = self.call("remove-package", timeout=REMOVE_TIMEOUT_SECONDS, check=False)
        if result.status != 0:
            raise apt_failure(result.error_text) or self.failure("remove-package", result)
        try:
            answer = json.loads(result.text)
            return bool(answer.get("removed")), [str(name) for name in answer.get("dependencies") or []]
        except (ValueError, AttributeError) as exc:
            raise NodeHelperError(f"The node helper on {self.address} answered {result.text[:200]!r}") from exc

    # ---- runs -------------------------------------------------------------------------------------------------------

    def put_run(self, name: str, text: str) -> None:
        self.answer("put-run", name, input=text)

    def get_result(self, name: str) -> bytes | None:
        """A result file, or None when the node has none."""
        result = self.call("get-result", name, check=False)
        if result.status == 3:
            return None
        if result.status != 0:
            raise self.failure("get-result", result)
        return result.stdout

    def remove_run(self, base: str) -> list[str]:
        return [str(name) for name in self.answer("remove-run", base).get("removed") or []]

    def stop_run(self, base: str, run_id: str) -> dict[str, Any]:
        """Asks the provider to stop a backup run: it fails the backup at its next step, so that vzdump cleans up after
        itself. The answer says whether the run file is still there."""
        return self.answer("stop-run", base, run_id)

    def clean_backup(self, base: str, *, freeze: bool) -> dict[str, Any]:
        """Repairs what a backup's task left on its VM when it ended without vzdump's clean-up, as when it was killed:
        the lock "backup", the snapshot access and fleecing images in QEMU and on the storage, a VM started for the
        backup, and with freeze the guest's frozen file systems. The answer names the VM, its lock before the repair,
        what was done and what stays, each with the command that clears it."""
        flag = ["freeze"] if freeze else []
        return self.answer("clean-backup", base, *flag, timeout=CLEAN_BACKUP_TIMEOUT_SECONDS)

    def clean_restore(self, base: str) -> dict[str, Any]:
        """Releases what a restore's task left behind when it ended without the provider's cleanup, as when it was
        killed: the NBD devices of the run whose task is gone, with their nbdkit, and the lock "create" of its VM.
        The answer names the devices released and, by device, why one was kept, and the VM with its lock."""
        return self.answer("clean-restore", base)

    def check_repository(self, repository: dict[str, Any], secrets: dict[str, str]) -> str | None:
        """Whether this node reaches a repository, given as a run file names it, with the secrets the run uses there:
        None when it does, and otherwise why not, in the words the run itself would use. The check opens the
        repository as the run would and writes nothing to it."""
        request = json.dumps({"repository": repository, "secrets": secrets}) + "\n"
        result = self.call("check-repository", input=request, timeout=CHECK_REPOSITORY_TIMEOUT_SECONDS, check=False)
        if result.status == 2 and "unknown command check-repository" in result.error_text:
            raise NodeHelperUnsupported(f"The node helper on {self.address} is too old to check a repository")
        if result.status != 0:
            raise self.failure("check-repository", result)
        try:
            answer = json.loads(result.text)
        except ValueError as exc:
            raise NodeHelperError(f"The node helper on {self.address} answered {result.text[:200]!r}") from exc
        if not isinstance(answer, dict) or not isinstance(answer.get("reachable"), bool):
            raise NodeHelperError(f"The node helper on {self.address} answered {result.text[:200]!r}")
        return None if answer["reachable"] else str(answer.get("reason") or "no reason given")

    def offer_secrets(self, base: str, secrets: dict[str, str]) -> SecretsOffer:
        """Has the helper keep a run's secrets for its task; returns once they are on offer."""
        channel = self.shell.start(quote_command([*HELPER_COMMAND, "hand-secrets", base]))
        try:
            channel.sendall((json.dumps(secrets) + "\n").encode())
        except (paramiko.SSHException, OSError, EOFError) as exc:
            channel.close()
            raise SshUnreachableError(f"The SSH connection to {self.address} broke while offering secrets: {exc}") from exc
        offer = SecretsOffer(channel, self.address, base)
        offer.wait_ready()
        return offer

    # ---- the node and the cluster -----------------------------------------------------------------------------------

    def nbd_devices(self) -> tuple[int, int]:
        answer = self.answer("nbd-devices")
        return int(answer.get("devices") or 0), int(answer.get("in_use") or 0)

    def cluster_info(self) -> dict[str, Any]:
        return self.answer("cluster-info")

    def collect_config(self, part: str, destination: BinaryIO) -> str:
        """Streams the node's configuration, "cluster" or "node", as a tar into destination, and answers the helper's
        messages. The stream is checked by the caller: a status of 0 says only that the helper ended."""
        result = self.shell.run(
            [*HELPER_COMMAND, "collect-config", part],
            check=False,
            timeout=COLLECT_TIMEOUT_SECONDS,
            output=destination,
            max_output=COLLECT_LIMIT_BYTES,
        )
        if result.status == 2 and "unknown command" in result.error_text:
            raise NodeHelperUnsupported(f"The node helper on {self.address} is too old to collect the configuration")
        if result.status != 0:
            raise self.failure("collect-config", result)
        return result.error_text

    def ensure_storage(self, name: str) -> bool:
        """Adds a backup server's own storage of type abr when the cluster lacks it; answers whether it added it."""
        return bool(self._storage_answer("ensure-storage", name).get("added"))

    def remove_storage(self, name: str) -> bool:
        """Removes a backup server's own storage; answers whether the cluster had it."""
        return bool(self._storage_answer("remove-storage", name).get("removed"))

    def _storage_answer(self, command: str, name: str) -> dict[str, Any]:
        result = self.call(command, name, check=False)
        if result.status == 2 and f"unknown command {command}" in result.error_text:
            raise NodeHelperUnsupported(f"The node helper on {self.address} is too old to {command.split('-')[0]} a storage")
        if result.status != 0:
            raise self.failure(command, result)
        try:
            answer = json.loads(result.text or "null")
        except ValueError as exc:
            raise NodeHelperError(f"The node helper on {self.address} answered {command} with {result.text[:200]!r}") from exc
        return answer if isinstance(answer, dict) else {}

    def remove_token(self, inventory_id: str) -> bool:
        return bool(self.answer("remove-token", inventory_id).get("removed"))

    def remove_key(self, inventory_id: str) -> bool:
        return bool(self.answer("remove-key", inventory_id).get("removed"))
