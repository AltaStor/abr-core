# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What is on the disks of a guest: its operating systems with what a change depends on, and what is encrypted."""

from __future__ import annotations

import contextlib
import posixpath
import shlex
from typing import Any, Mapping

from python.srv.convert import appliance, profiles, registry, support, windows_files
from python.srv.flr.worker import WorkerError

LARGEST_TEXT = 1 << 20
LARGEST_MODULE_LIST = 32 << 20
# The type of a swap partition that holds a hibernated Linux
LINUX_HIBERNATED = "swsuspend"


def _answer(call: Any, *arguments: Any) -> str:
    """What libguestfs tells, or an empty text when it cannot tell."""
    with contextlib.suppress(RuntimeError):
        value = call(*arguments)
        return "" if value == "unknown" else str(value)
    return ""


def read_text(g: Any, path: str, largest: int = LARGEST_TEXT) -> str:
    """A text file of the guest, or an empty text without one. A longer file than expected is not read."""
    with contextlib.suppress(RuntimeError):
        if g.is_file(path, followsymlinks=True) and g.filesize(path) <= largest:
            return g.read_file(path).decode("utf-8", "replace")
    return ""


def os_release(text: str) -> dict[str, str]:
    found = {}
    for line in text.splitlines():
        name, sign, value = line.strip().partition("=")
        if sign and not name.startswith("#"):
            with contextlib.suppress(ValueError):
                found[name] = "".join(shlex.split(value))
    return found


def module_name(path: str) -> str:
    """virtio_scsi for kernel/drivers/scsi/virtio_scsi.ko.xz"""
    return posixpath.basename(path).partition(".ko")[0].replace("-", "_")


def _modules(g: Any, folder: str) -> list[str]:
    """The modules of a kernel that some platform needs, built in or as a file."""
    lines = []
    for name in ("modules.dep", "modules.builtin"):
        lines += read_text(g, f"{folder}/{name}", LARGEST_MODULE_LIST).splitlines()
    return sorted({module_name(line.partition(":")[0]) for line in lines} & profiles.known_linux_modules())


def _kernels(g: Any) -> list[dict[str, Any]]:
    """The installed kernels. The folder of a removed one often stays, without its image."""
    found = []
    with contextlib.suppress(RuntimeError):
        for version in sorted(g.ls("/lib/modules")):
            folder = f"/lib/modules/{version}"
            images = (f"/boot/vmlinuz-{version}", f"{folder}/vmlinuz")
            if any(g.is_file(image, followsymlinks=True) for image in images):
                found.append({"version": version, "modules": _modules(g, folder)})
    return found


def _describe_linux(g: Any, system: dict[str, Any]) -> None:
    release = os_release(read_text(g, "/etc/os-release") or read_text(g, "/usr/lib/os-release"))
    system["distribution"] = release.get("ID") or system["distribution"]
    system["version"] = release.get("VERSION_ID") or system["version"]
    name = release.get("PRETTY_NAME") or f"{release.get('NAME') or system['distribution']} {system['version']}"
    system["name"] = name.strip()
    system["kernels"] = _kernels(g)


def _windows_name(system: dict[str, Any]) -> str:
    """Windows 11 still calls itself Windows 10 in its registry."""
    name = system["name"]
    if system["variant"] == "client" and system["build"] >= 22000:
        name = name.replace("Windows 10", "Windows 11")
    return name or "Windows"


def _windows_drivers(g: Any, drive: str) -> tuple[list[str], list[str]]:
    """What Windows has of the drivers that some platform needs: services with their files, and driver packages."""
    services = []
    with registry.opened(g, "SYSTEM") as hive:
        for name in profiles.known_windows_drivers():
            key = f"{hive.control_set()}\\Services\\{name}"
            if hive.get(key, "Start") is not None:
                path = windows_files.program_path(hive.get(key, "ImagePath") or "", name, drive)
                if path and g.is_file(windows_files.guest_path(g, path)):
                    services.append(name)
    store = windows_files.guest_path(g, "/Windows/System32/DriverStore/FileRepository")
    stored = {name.partition(".inf_")[0].lower() + ".inf" for name in g.ls(store)} if g.is_dir(store) else set()
    return services, sorted(stored.intersection(profiles.known_windows_inf()))


def _complete_registry(g: Any, system: Mapping[str, Any], folder: str) -> int:
    """Replays the log of the registry, without which hivex opens none that Windows had in use. Answers how many
    entries the registry lacked. The system stays mounted."""
    if registry.is_complete(g, "SYSTEM"):
        return 0
    g.umount_all()
    appliance.mount_system(g, system["mountpoints"], write=True)
    return registry.replay_log(g, "SYSTEM", folder)


def _describe_windows(g: Any, root: str, system: dict[str, Any], folder: str) -> None:
    build = _answer(g.inspect_get_build_id, root)
    system["build"] = int(build) if build.isdigit() else 0
    variant = _answer(g.inspect_get_product_variant, root)
    system["variant"] = (
        "client" if variant == "Client" else "server" if variant.startswith(("Server", "Domain")) else ""
    )
    system["name"] = _windows_name(system)
    system["distribution"] = "windows"
    with contextlib.suppress(RuntimeError):
        # Windows marks its hibernation file while a session is in it, also after a shutdown with Fast Startup.
        head = g.pread(g.case_sensitive_path("/hiberfil.sys"), 4, 0)
        system["hibernated"] = head.lower() == b"hibr"
    if system["hibernated"]:
        return
    drives = {device: letter.upper() for letter, device in dict(g.inspect_get_drive_mappings(root)).items()}
    system["drive"] = drives.get(root, "C")
    system["registry_entries"] = _complete_registry(g, system, folder)
    system["drivers"], system["driver_packages"] = _windows_drivers(g, system["drive"])


def _describe(g: Any, root: str, hibernated_linux: bool, folder: str) -> dict[str, Any]:
    family = _answer(g.inspect_get_type, root)
    system: dict[str, Any] = {
        "family": family,
        "distribution": _answer(g.inspect_get_distro, root),
        "name": _answer(g.inspect_get_product_name, root),
        "version": f"{g.inspect_get_major_version(root)}.{g.inspect_get_minor_version(root)}",
        "build": 0,
        "variant": "",
        "architecture": _answer(g.inspect_get_arch, root),
        "hostname": _answer(g.inspect_get_hostname, root),
        "root": root,
        "mountpoints": dict(g.inspect_get_mountpoints(root)),
        "hibernated": family == profiles.LINUX and hibernated_linux,
        "kernels": [],
        "drivers": [],
        "driver_packages": [],
        "drive": "",
        "registry_entries": 0,
    }
    if family not in (profiles.WINDOWS, profiles.LINUX):
        return system
    try:
        appliance.mount_system(g, system["mountpoints"], write=False)
        if family == profiles.WINDOWS:
            _describe_windows(g, root, system, folder)
        else:
            _describe_linux(g, system)
    finally:
        g.umount_all()
    return system


def _volume_types(g: Any) -> dict[str, str]:
    """The type of each volume, also of those that libguestfs does not list as file systems."""
    types = {device: str(kind) for device, kind in g.list_filesystems().items()}
    for device in (*g.list_partitions(), *g.list_devices(), *g.lvs()):
        if types.get(device) in (None, "unknown"):
            types[device] = _answer(g.vfs_type, device)
    return types


def inspect(g: Any, folder: str) -> dict[str, Any]:
    """The operating systems, and the volumes that are encrypted or damaged, or whose log was replayed to read them.
    folder is a local one for files on their way. Nothing stays mounted."""
    types = _volume_types(g)
    encrypted = [
        {"device": device, "type": kind.lower()} for device, kind in types.items() if kind.lower() in support.ENCRYPTED
    ]
    damaged = [
        device
        for device, kind in types.items()
        if kind == "ntfs" and appliance.ntfs_state(g, device) == appliance.NTFS_DAMAGED
    ]
    replayed = appliance.replay_windows_logs(g, [device for device, kind in types.items() if kind == "ntfs"])
    try:
        roots = g.inspect_os()
    except RuntimeError as exc:
        raise WorkerError("inspection_failed", f"The guest could not be inspected: {exc}") from None
    hibernated_linux = LINUX_HIBERNATED in types.values()
    systems = [_describe(g, root, hibernated_linux, folder) for root in roots]
    return {"systems": systems, "encrypted": encrypted, "damaged": damaged, "replayed": replayed}
