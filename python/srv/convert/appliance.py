# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The libguestfs appliance that a guest's disks are opened in, and its calls that need more than one step."""

from __future__ import annotations

import contextlib
import os
from typing import Any, Callable, Iterable, Mapping

from python.srv.flr.worker import WorkerError, kvm_state

MEMORY_MIB = 1024
PROCESSORS = 4
# What a change of the guest needs. A folder for data that lies on a volume of its own is never mounted.
SYSTEM_FOLDERS = frozenset(
    {
        "/",
        "/boot",
        "/boot/efi",
        "/efi",
        "/etc",
        "/opt",
        "/tmp",
        "/usr",
        "/usr/lib",
        "/var",
        "/var/cache",
        "/var/lib",
        "/var/tmp",
    }
)
# What ntfs-3g answers for a volume it does not open to write. It cannot read a damaged one at all. 14 is its answer for
# a hibernated Windows and for many a volume that was only cut off.
NTFS_DAMAGED, NTFS_NOT_CLOSED = 13, (14, 15)


def reason(exc: BaseException) -> str:
    """The cause at the end of a libguestfs message."""
    return str(exc).strip().rsplit(": ", 1)[-1]


def start(
    drives: Iterable[Mapping[str, Any]], spec: Mapping[str, Any], folder: str, emit: Callable[..., None]
) -> tuple[Any, bool]:
    """Starts the appliance with the drives, each the arguments of add_drive_opts. Answers it and whether it has KVM."""
    import guestfs  # Debian's python3-guestfs, in the system Python only

    g = guestfs.GuestFS(python_return_dict=True, close_on_exit=False)
    g.set_autosync(False)
    g.set_tmpdir(folder)
    if spec.get("cache_dir"):
        g.set_cachedir(str(spec["cache_dir"]))
    g.set_memsize(int(spec.get("memsize") or MEMORY_MIB))
    g.set_smp(min(PROCESSORS, os.cpu_count() or 1))
    g.set_network(False)
    why = "turned off for this session" if spec.get("kvm") == "off" else kvm_state()
    if why:
        g.set_backend_settings(["force_tcg"])
        text = f"KVM is not available ({why}): the guest is opened under TCG emulation, 3 to 10 times slower"
        emit("log", level="warning", message=text)
    for drive in drives:
        g.add_drive_opts(**drive)
    try:
        g.launch()
    except RuntimeError as exc:
        g.close()
        raise WorkerError("open_failed", f"The appliance did not start: {exc}") from None
    with contextlib.suppress(RuntimeError):
        # The appliance takes the server's LVM settings, which leave guest volume groups inactive.
        g.vg_activate_all(True)
    if g.feature_available(["ldm"]):
        with contextlib.suppress(RuntimeError):
            g.ldmtool_create_all()
    return g, not why


def nbd_drive(socket: str) -> dict[str, Any]:
    """A drive that is only read: what the appliance writes stays in an overlay of its own."""
    return {"filename": "", "readonly": True, "format": "raw", "protocol": "nbd", "server": [f"unix:{socket}"]}


def overlay_drive(path: str) -> dict[str, Any]:
    return {"filename": path, "readonly": False, "format": "qcow2", "cachemode": "writeback"}


def iso_drive(path: str, label: str) -> dict[str, Any]:
    """An ISO of the server, which the appliance has under its label."""
    return {"filename": path, "readonly": True, "format": "raw", "label": label}


def mount_system(g: Any, mountpoints: Mapping[str, str], *, write: bool) -> None:
    """Mounts what a change of the guest needs, the outer folders first."""
    for folder in sorted(mountpoints, key=len):
        if folder not in SYSTEM_FOLDERS:
            continue
        try:
            (g.mount if write else g.mount_ro)(mountpoints[folder], folder)
        except RuntimeError as exc:
            raise WorkerError("mount_failed", f"{folder} of the guest did not mount: {reason(exc)}") from None


def ntfs_state(g: Any, device: str) -> int:
    with contextlib.suppress(RuntimeError):
        return g.ntfs_3g_probe(True, device)
    return 0


def _holds_windows(g: Any, device: str) -> bool:
    try:
        g.mount_ro(device, "/")
    except RuntimeError:
        return False
    try:
        return g.is_dir(g.case_sensitive_path("/Windows/System32/config"))
    except RuntimeError:
        return False
    finally:
        g.umount("/")


def replay_windows_logs(g: Any, volumes: Iterable[str]) -> list[str]:
    """Replays the log of each NTFS volume with a Windows that did not close it, as in a backup of a running VM that did
    not quiesce it. Answers these volumes. Its registry can be torn until then, so this comes before an inspection.

    ntfs-3g drops the log in place of replaying it, so the kernel's ntfs3 mounts the volume once. It needs force, since
    Windows marks a volume it has open as dirty. Volumes of data are left to the guest.
    """
    replayed = []
    for device in volumes:
        if ntfs_state(g, device) not in NTFS_NOT_CLOSED or not _holds_windows(g, device):
            continue
        try:
            g.mount_vfs("rw,force", "ntfs3", device, "/")
        except RuntimeError as exc:
            text = f"Windows did not close its volume {device}, and the volume's log cannot be replayed: {reason(exc)}"
            raise WorkerError("mount_failed", text) from None
        g.umount("/")
        replayed.append(device)
    return replayed
