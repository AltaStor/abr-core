# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What a Windows guest needs to start on other hardware: the driver of its disk, its other disks online, a boot loader
where a new firmware looks for one, and a check of a volume that was not closed."""

from __future__ import annotations

from python.srv.convert import appliance, profiles, registry, windows_files
from python.srv.convert.context import Context
from python.srv.convert.registry import BINARY, DWORD, EXPAND_SZ, MULTI_SZ, SZ
from python.srv.flr.worker import WorkerError

BOOT_START = 0
SCSI_CLASS = bytes.fromhex("7be9364d25e3ce11bfc108002be10318")
# The bus of a storage driver, and the bus it finds its devices on, as its package says it: SAS, and PCI
BUS_TYPE, PCI_BUS = 10, "5"
# Every disk comes online when Windows first sees it. Servers leave those of a shared bus offline.
ALL_ONLINE = 1
ESP_TYPE = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
WINDOWS_LOADER, BOOT_MENU = "/EFI/Microsoft/Boot/bootmgfw.efi", "/EFI/Microsoft/Boot/BCD"
FALLBACK_LOADER = "/EFI/Boot/bootx64.efi"
# Windows notes here whether its last start went well and whether a shutdown ended it, each as a byte.
BOOT_STATUS, LAST_START = "/Windows/bootstat.dat", 10


def has_driver(context: Context, hive: registry.Hive, name: str) -> bool:
    """Whether Windows has the service of a driver and its file."""
    key = f"{hive.control_set()}\\Services\\{name}"
    if hive.get(key, "Start") is None:
        return False
    path = windows_files.program_path(hive.get(key, "ImagePath") or "", name, str(context.system["drive"]))
    return bool(path) and context.g.is_file(windows_files.guest_path(context.g, path))


def _start_at_boot(context: Context, hive: registry.Hive, name: str) -> None:
    """Windows gives a driver a StartOverride when it started without it. This key would turn the driver off again."""
    changed = False
    for control_set in hive.control_sets():
        key = f"{control_set}\\Services\\{name}"
        if not hive.has(key):
            continue
        if hive.get(key, "Start") != BOOT_START:
            hive.set(key, Start=(DWORD, BOOT_START))
            changed = True
        changed = hive.remove(f"{key}\\StartOverride") or changed
    if changed:
        context.changed(f"set the driver {name} to start with Windows")


def _add_boot_driver(context: Context, hive: registry.Hive, name: str, package: profiles.DriverPackage) -> None:
    """Puts a driver of the ISO in place, as an installation into a Windows that is not running leaves it: its file,
    its service, and the entries that tell Plug and Play which devices it is for."""
    local = f"{context.folder}/payload/drivers/{name}/{name}.sys"
    path = windows_files.guest_path(context.g, f"/Windows/System32/drivers/{name}.sys")
    windows_files.write_driver(context.g, local, path)
    for control_set in hive.control_sets():
        key = f"{control_set}\\Services\\{name}"
        hive.set(
            key,
            Type=(DWORD, 1),
            Start=(DWORD, BOOT_START),
            ErrorControl=(DWORD, 1),
            Group=(SZ, "SCSI miniport"),
            ImagePath=(EXPAND_SZ, f"system32\\drivers\\{name}.sys"),
        )
        hive.set(f"{key}\\Parameters", BusType=(DWORD, BUS_TYPE))
        hive.set(f"{key}\\Parameters\\PnpInterface", **{PCI_BUS: (DWORD, 1)})
    inf, configuration = f"abr_{name}.inf", "abr_boot"
    label = f"{inf}_amd64_0"
    hive.set(
        f"DriverDatabase\\DriverInfFiles\\{inf}",
        default=(MULTI_SZ, [label]),
        Active=(SZ, label),
        Configurations=(MULTI_SZ, [configuration]),
    )
    driver = f"DriverDatabase\\DriverPackages\\{label}"
    hive.set(driver, Version=(BINARY, bytes.fromhex("00ff090000000000") + SCSI_CLASS + bytes(24)))
    hive.set(f"{driver}\\Configurations\\{configuration}", ConfigFlags=(DWORD, 0), Service=(SZ, name))
    for device in package.devices:
        hive.set(f"DriverDatabase\\DeviceIds\\PCI\\{device}", **{inf: (BINARY, b"\x01\xff\x00\x00")})
        hive.set(f"{driver}\\Descriptors\\PCI\\{device}", Configuration=(SZ, configuration))
    context.changed(
        f"added the driver {name} {context.options['payloads'].get('iso_version')}, which starts with Windows"
    )


def _bring_disks_online(context: Context, hive: registry.Hive) -> None:
    """The disks are new ones for Windows. The guest sets its own policy back once they are online."""
    key = "Services\\partmgr\\Parameters"
    before = hive.get(f"{hive.control_set()}\\{key}", "SanPolicy")
    if before == ALL_ONLINE:
        return
    for control_set in hive.control_sets():
        hive.set(f"{control_set}\\{key}", SanPolicy=(DWORD, ALL_ONLINE))
    context.first_boot["set_san_policy"] = {"value": before}
    context.changed("set the SAN policy, so that every disk comes online")


def prepare_boot(context: Context) -> None:
    packages = context.target.windows.packages
    with registry.opened(context.g, "SYSTEM", write=True) as hive:
        for name in context.boot.windows_drivers:
            if has_driver(context, hive, name):
                _start_at_boot(context, hive, name)
            elif name in packages:
                _add_boot_driver(context, hive, name, packages[name])
            else:
                text = f"Windows has no driver {name}, which it needs for its disks on {context.target.name}"
                raise WorkerError("driver_missing", text)
        _bring_disks_online(context, hive)


def _clear_boot_status(context: Context) -> None:
    """Windows restarts after the check. Together with the start that was cut off when the backup was taken, these
    would be two failed starts, after which the recovery comes up in place of Windows."""
    path = windows_files.guest_path(context.g, BOOT_STATUS)
    if context.g.is_file(path) and len(context.g.pread(path, 2, LAST_START)) == 2:
        context.g.pwrite(path, b"\1\1", LAST_START)


def check_disk(context: Context) -> None:
    """A volume that was not closed is checked when Windows starts, as chkdsk /f asks for it. Windows takes the entry
    away after the check."""
    if not context.replayed:
        return
    check = f"autocheck autochk /p \\??\\{context.system['drive']}:"
    with registry.opened(context.g, "SYSTEM", write=True) as hive:
        for control_set in hive.control_sets():
            key = f"{control_set}\\Control\\Session Manager"
            programs = hive.get(key, "BootExecute") or []
            if check not in programs:
                hive.set(key, BootExecute=(MULTI_SZ, [check, *programs]))
    _clear_boot_status(context)
    context.changed(f"set a check of {context.system['drive']}: for the first start, since Windows had not closed it")


def _efi_partitions(context: Context) -> list[str]:
    found = []
    for partition in context.g.list_partitions():
        disk, number = context.g.part_to_dev(partition), context.g.part_to_partnum(partition)
        if context.g.part_get_parttype(disk) == "gpt" and context.g.part_get_gpt_type(disk, number) == ESP_TYPE:
            found.append(partition)
    return found


def _add_loader(context: Context, partition: str) -> bool:
    """Answers whether the partition, which is mounted, has the boot loader of Windows."""
    g = context.g
    loader, menu, fallback = (
        windows_files.guest_path(g, path) for path in (WINDOWS_LOADER, BOOT_MENU, FALLBACK_LOADER)
    )
    if not g.is_file(loader):
        return False
    if not g.is_file(menu):
        raise WorkerError("loader_missing", f"The EFI partition {partition} has no boot configuration of Windows")
    if not g.is_file(fallback):
        g.mkdir_p(fallback.rpartition("/")[0])
        g.cp(loader, fallback)
        context.changed(f"copied the boot loader to {FALLBACK_LOADER}, where a new firmware looks for it")
    return True


def check_loader(context: Context) -> None:
    """The entry of Windows in the firmware stays with the source VM. The new firmware starts the fallback loader."""
    if context.options.get("firmware") != "efi":
        return
    g = context.g
    g.umount_all()
    try:
        found = False
        for partition in _efi_partitions(context):
            g.mount(partition, "/")
            try:
                found = _add_loader(context, partition) or found
            finally:
                g.umount("/")
    finally:
        appliance.mount_system(g, context.system["mountpoints"], write=True)
    if not found:
        raise WorkerError("loader_missing", "No EFI partition of the guest has the boot loader of Windows")
