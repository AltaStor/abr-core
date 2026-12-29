# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from python.srv.core.storage_tool import missing_s3_keys

MOUNTINFO = Path("/proc/self/mountinfo")
SMB_FILESYSTEMS = frozenset({"cifs", "smb3", "smbfs"})
NFS_FILESYSTEMS = frozenset({"nfs", "nfs4"})
CHECK_NAME = "share_mount"


@dataclass(frozen=True)
class Mount:
    point: Path
    fstype: str
    source: str
    id: str = ""


def _unescape(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def read_mounts(mountinfo: Path | None = None) -> list[Mount]:
    mounts: list[Mount] = []
    for line in (mountinfo or MOUNTINFO).read_text(encoding="utf-8", errors="replace").splitlines():
        fields = line.split()
        if "-" not in fields:
            continue
        separator = fields.index("-")
        if len(fields) < separator + 3 or len(fields) < 5:
            continue
        mounts.append(Mount(Path(_unescape(fields[4])), fields[separator + 1], _unescape(fields[separator + 2]), fields[0]))
    return mounts


def mount_holding(path: Path, mounts: list[Mount]) -> Mount | None:
    best: Mount | None = None
    for mount in mounts:
        if mount.point != path and mount.point not in path.parents:
            continue
        if best is None or len(mount.point.parts) >= len(best.point.parts):
            best = mount
    return best


def mount_id(path: str) -> str:
    try:
        holding = mount_holding(Path(os.path.abspath(path)), read_mounts())
    except OSError:
        return ""
    return holding.id if holding else ""


def unc_parts(value: str) -> list[str]:
    return [part for part in value.replace("\\", "/").split("/") if part]


def _addresses(host: str) -> set[str]:
    try:
        return {str(entry[4][0]) for entry in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        return set()


def same_server(first: str, second: str) -> bool:
    if first.strip().lower() == second.strip().lower():
        return True
    return bool(_addresses(first) & _addresses(second))


def is_this_appliance(host: str) -> bool:
    name = host.strip().lower()
    if name in {"localhost", socket.gethostname().lower(), socket.getfqdn().lower()}:
        return True
    for address in _addresses(host):
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                probe.bind((address, 0))
            return True
        except OSError:
            continue
    return False


def samba_share_path(name: str) -> str | None:
    testparm = shutil.which("testparm") or ("/usr/bin/testparm" if Path("/usr/bin/testparm").exists() else None)
    if testparm is None:
        raise FileNotFoundError("testparm is not installed")
    completed = subprocess.run(
        [testparm, "-s", f"--section-name={name}", "--parameter-name=path"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    value = completed.stdout.strip()
    if completed.returncode != 0 or not value:
        return None
    return value


def _check(status: str, message: str, **found: str) -> dict[str, Any]:
    return {"name": CHECK_NAME, "status": status, "message": message, **found}


def _managed_check(repository: dict[str, Any], mountinfo: Path | None) -> dict[str, Any]:
    from python.srv.services import repository_mounts

    point = Path(str(repository.get("path") or ""))
    unc = "\\\\" + "\\".join(unc_parts(repository_mounts.expected_source(repository)))
    try:
        found = [mount for mount in read_mounts(mountinfo) if mount.point == point]
    except OSError as exc:
        return _check("warning", f"Could not read what is mounted at {point} ({exc}), so it is not known to be {unc}")
    mount = found[-1] if found else None
    if mount is not None and repository_mounts._same_source(mount, repository):
        return _check("ok", f"{point} is {unc}, mounted by this server")
    record_id = str(repository.get("id") or "")
    reason = repository_mounts.problem(record_id)
    there = "nothing is mounted there" if mount is None else f"{mount.source} is mounted there instead"
    if repository_mounts.attempt_running(record_id):
        there += ", and an attempt to mount it is in progress"
    return _check(
        "failed",
        f"The share {unc} is not mounted at {point}: {there}" + (f"; the last attempt said: {reason}" if reason else ""),
        share=unc,
        path=str(point),
        found=there + (f"; the last attempt to mount it said: {reason}" if reason else ""),
        managed=True,
    )


def share_mount_check(repository: dict[str, Any], mountinfo: Path | None = None, *, samba: bool = False) -> dict[str, Any] | None:
    if str(repository.get("type") or "").strip().lower() != "smb":
        return None
    metadata = repository.get("metadata") if isinstance(repository.get("metadata"), dict) else {}
    if metadata.get("support_hyperv"):
        if samba:
            from python.srv.services import repository_shares

            problem = repository_shares.samba_serving_problem(repository)
            if problem:
                return _check("failed", problem)
        return _check("ok", "The share is this backup server's own share of the folder")
    if metadata.get("managed_mount"):
        return _managed_check(repository, mountinfo)
    server = str(repository.get("server") or metadata.get("server") or "").strip().strip("\\/")
    share = unc_parts(str(repository.get("share") or metadata.get("share") or ""))
    if not server or not share:
        return None
    unc = "\\\\" + "\\".join([server, *share])
    path = Path(str(repository.get("path") or "")).expanduser().resolve()
    try:
        mount = mount_holding(path, read_mounts(mountinfo))
    except OSError as exc:
        return _check("warning", f"Could not read what is mounted at {path} ({exc}), so it is not known to be {unc}")
    if mount is None:
        return _check("warning", f"Could not find what is mounted at {path}, so it is not known to be {unc}")
    relative = list(path.relative_to(mount.point).parts)

    if mount.fstype in SMB_FILESYSTEMS:
        source = unc_parts(mount.source)
        if not source:
            return _check("warning", f"{path} is on an SMB mount of {mount.source!r}, which does not name a share")
        location = [*source[1:], *relative]
        mounted = "\\\\" + "\\".join([source[0], *location])
        if same_server(source[0], server) and [part.lower() for part in location] == [part.lower() for part in share]:
            return _check("ok", f"{path} is {mounted}, mounted at {mount.point}")
        return _check(
            "failed",
            f"{path} is not the share {unc}: it is {mounted}, mounted at {mount.point}. Give the share that is "
            f"mounted there, or mount {unc} at {path}",
            share=unc,
            path=str(path),
            found=f"{mounted} is mounted there instead",
        )

    if mount.fstype in NFS_FILESYSTEMS:
        host = mount.source.split(":", 1)[0].strip("[]")
        if same_server(host, server):
            return _check(
                "warning",
                f"{path} is on the NFS export {mount.source} of the same server as {unc}; that the export and the "
                "share are the same folder cannot be checked from here",
            )
        return _check(
            "failed",
            f"{path} is not the share {unc}: it is on the NFS export {mount.source}, mounted at {mount.point}, "
            f"of another server. Mount {unc} at {path}",
            share=unc,
            path=str(path),
            found=f"the NFS export {mount.source} of another server is mounted there instead",
        )

    if is_this_appliance(server):
        try:
            exported = samba_share_path(share[0])
        except (OSError, subprocess.SubprocessError) as exc:
            return _check(
                "warning",
                f"The share {unc} is on this backup server, but its Samba configuration could not be read ({exc}), "
                f"so it is not known to share {path}",
            )
        if exported is None:
            return _check(
                "failed",
                f"This backup server has no Samba share named {share[0]}, so {unc} does not exist",
                share=unc,
                path=str(path),
                found=f"this backup server has no Samba share named {share[0]}",
            )
        served = Path(exported).expanduser().resolve().joinpath(*share[1:])
        if served == path:
            return _check("ok", f"The share {unc} is served by this backup server from {path}")
        return _check(
            "failed",
            f"{path} is not the share {unc}: this backup server shares {served} under that name. Give {served} as the "
            "folder, or the share of this folder",
            share=unc,
            path=str(path),
            found=f"this backup server shares {served} under that name",
        )
    return _check(
        "failed",
        f"{path} is not the share {unc}: it is a folder on this backup server's own {mount.fstype} filesystem at "
        f"{mount.point}, so the Hyper-V hosts would write to the share and this backup server to its own disk. "
        f"Mount the share at {path} first (for example mount -t cifs //{server}/{'/'.join(share)} {path}), "
        "then add the repository",
        share=unc,
        path=str(path),
        found=f"it is a folder on this backup server's own {mount.fstype} filesystem at {mount.point}",
    )


class ShareNotMountedError(RuntimeError):
    pass


def unmounted_share_message(repository: dict[str, Any], mountinfo: Path | None = None) -> str | None:
    """Why a repository cannot be used: its share is not mounted, the disk its folder lies on is not, or an S3
    repository has no keys to sign in with."""
    from python.srv.services import repository_disk

    without_keys = missing_s3_keys(repository)
    if without_keys:
        return without_keys
    check = share_mount_check(repository, mountinfo)
    if not check or check.get("status") != "failed":
        return repository_disk.missing_disk_message(repository, mountinfo)
    name = str(repository.get("name") or repository.get("id") or "")
    if check.get("managed"):
        return (
            f"The share {check['share']} of repository {name} is not mounted at {check['path']}: {check['found']}. "
            "This server mounts it itself and keeps trying; edit the repository if its address or password changed"
        )
    return (
        f"The share {check['share']} of repository {name} is not mounted at {check['path']}: {check['found']}. "
        "Mount it there, then try again"
    )


def mount_if_managed(repository: dict[str, Any]) -> str | None:
    from python.srv.services import repository_mounts
    from python.srv.services.api_errors import ApiError

    if not repository_mounts.is_managed(repository):
        return None
    try:
        repository_mounts.ensure_mounted(repository)
    except ApiError as exc:
        return exc.message
    return None


def ensure_share_mounted(repository: dict[str, Any] | None) -> None:
    """Refuse a repository that cannot be used, such as one whose share or disk is not mounted, before anything is
    written into its folder."""
    from python.srv.services import repository_disk

    if not isinstance(repository, dict):
        return
    failure = mount_if_managed(repository)
    if failure:
        raise ShareNotMountedError(failure)
    message = unmounted_share_message(repository)
    if message:
        raise ShareNotMountedError(message)
    repository_disk.remember_mount(repository)
