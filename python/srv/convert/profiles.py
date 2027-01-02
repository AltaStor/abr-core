# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The guest profiles: which guests can be changed, and what a guest needs on each platform.

They are data, one file for each platform. A new platform or a new version of a guest changes no code.
"""

from __future__ import annotations

import functools
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

FOLDER = Path(__file__).with_name("profiles")
PLATFORMS = ("vsphere", "hyper-v", "proxmox-ve")
WINDOWS, LINUX = "windows", "linux"


class ProfileError(ValueError):
    pass


@dataclass(frozen=True)
class Hardware:
    """What a guest needs to use a model of a controller or an adapter. Of windows_inf it needs one."""

    linux_modules: tuple[str, ...] = ()
    windows_drivers: tuple[str, ...] = ()
    windows_inf: tuple[str, ...] = ()

    def __add__(self, other: Hardware) -> Hardware:
        return Hardware(
            tuple(dict.fromkeys(self.linux_modules + other.linux_modules)),
            tuple(dict.fromkeys(self.windows_drivers + other.windows_drivers)),
            tuple(dict.fromkeys(self.windows_inf + other.windows_inf)),
        )


@dataclass(frozen=True)
class DriverPackage:
    """A package on the ISO. One with devices is put in place before Windows starts."""

    folder: str
    devices: tuple[str, ...] = ()


@dataclass(frozen=True)
class WindowsPayload:
    """What Windows gets on a platform: driver packages from an ISO, and the installer of its guest tools, which is on
    the ISO, a file of its own or on a CD in the VM. installed_as is how Windows names the tools once they are there."""

    tools: str = ""
    installed_as: str = ""
    iso: str = ""
    iso_version: str = ""
    installer: str = ""
    installer_file: str = ""
    cd_installer: str = ""
    installer_arguments: str = ""
    packages: Mapping[str, DriverPackage] = field(default_factory=dict)


@dataclass(frozen=True)
class WindowsLeftovers:
    """What of a platform Windows does not need on another one. Names of services belong to the tools alone, and a
    driver can have the name of one of Windows. folders and registry_keys are what an uninstaller leaves, and what is
    removed in its place when it refuses to run."""

    vendors: tuple[str, ...] = ()
    products: tuple[str, ...] = ()
    services: tuple[str, ...] = ()
    drivers: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()
    folders: tuple[str, ...] = ()
    registry_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class PlatformProfile:
    """bios_boot is what a BIOS guest needs besides the controller of its disks, status how the first boot of a guest
    reports: kvp, guestinfo or file."""

    platform: str
    name: str
    version: int
    controllers: Mapping[str, Hardware]
    adapters: Mapping[str, Hardware]
    bios_boot: Hardware = Hardware()
    windows: WindowsPayload = WindowsPayload()
    leftovers: WindowsLeftovers = WindowsLeftovers()
    status: str = "file"

    def boot_hardware(self, controller: str, firmware: str) -> Hardware:
        """What the guest needs to find the disk it boots from."""
        if controller not in self.controllers:
            raise ProfileError(f"The profile of {self.platform} has no disk controller {controller}")
        found = self.controllers[controller]
        return found + self.bios_boot if firmware == "bios" else found

    def network_hardware(self, adapter: str) -> Hardware:
        if adapter not in self.adapters:
            raise ProfileError(f"The profile of {self.platform} has no network adapter {adapter}")
        return self.adapters[adapter]


@dataclass(frozen=True)
class WindowsRelease:
    name: str
    variant: str
    build: int
    and_later: bool
    virtio_win: str = ""

    def covers(self, variant: str, build: int) -> bool:
        return variant == self.variant and (build == self.build or (self.and_later and build > self.build))


@dataclass(frozen=True)
class LinuxRelease:
    name: str
    id: str
    versions: tuple[str, ...]

    def covers(self, distribution: str, version: str) -> bool:
        return distribution == self.id and any(
            version == known or version.startswith(known + ".") for known in self.versions
        )


@dataclass(frozen=True)
class GuestProfile:
    """free_space is the MiB that have to be free, by the family and the mount point."""

    version: int
    architectures: tuple[str, ...]
    windows: tuple[WindowsRelease, ...]
    linux: tuple[LinuxRelease, ...]
    free_space: Mapping[str, Mapping[str, int]] = field(default_factory=dict)


def _read(name: str) -> dict[str, Any]:
    try:
        return tomllib.loads((FOLDER / f"{name}.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProfileError(f"The guest profile {name} cannot be read: {exc}") from None


def _hardware(models: Mapping[str, Mapping[str, Any]]) -> dict[str, Hardware]:
    return {model: Hardware(**{key: tuple(values) for key, values in needs.items()}) for model, needs in models.items()}


def _payload(data: Mapping[str, Any]) -> WindowsPayload:
    packages = {
        name: DriverPackage(item["folder"], tuple(item.get("devices", ())))
        for name, item in data.get("packages", {}).items()
    }
    return WindowsPayload(**{**data, "packages": packages})


@functools.cache
def platform(name: str) -> PlatformProfile | None:
    """None for a platform whose VMs have no real guest, which is the mock one."""
    if name not in PLATFORMS:
        return None
    data = _read(name)
    return PlatformProfile(
        platform=data["platform"],
        name=data["name"],
        version=data["version"],
        controllers=_hardware(data["controllers"]),
        adapters=_hardware(data["adapters"]),
        bios_boot=_hardware({"boot": data.get("bios_boot", {})})["boot"],
        windows=_payload(data.get("windows", {})),
        leftovers=WindowsLeftovers(**{key: tuple(items) for key, items in data.get("windows_leftovers", {}).items()}),
        status=data["status"],
    )


@functools.cache
def guests() -> GuestProfile:
    data = _read("guests")
    return GuestProfile(
        version=data["version"],
        architectures=tuple(data["architectures"]),
        windows=tuple(
            WindowsRelease(
                item["name"],
                item["variant"],
                item.get("build") or item["from_build"],
                and_later="from_build" in item,
                virtio_win=item["virtio_win"],
            )
            for item in data["windows"]
        ),
        linux=tuple(LinuxRelease(item["name"], item["id"], tuple(item["versions"])) for item in data["linux"]),
        free_space=data["free_space"],
    )


@functools.cache
def _all_hardware() -> Hardware:
    """What any platform asks for: an inspection looks for all of it, so it serves every target."""
    found = Hardware()
    for name in PLATFORMS:
        profile = platform(name)
        for hardware in (*profile.controllers.values(), *profile.adapters.values(), profile.bios_boot):
            found += hardware
    return found


def known_linux_modules() -> frozenset[str]:
    return frozenset(_all_hardware().linux_modules)


def known_windows_drivers() -> tuple[str, ...]:
    return _all_hardware().windows_drivers


def known_windows_inf() -> tuple[str, ...]:
    return _all_hardware().windows_inf


def windows_release(system: Mapping[str, Any]) -> WindowsRelease | None:
    """The release an inspected Windows belongs to, or None for one that is not changed."""
    variant, build = str(system["variant"]), int(system["build"])
    return next((release for release in guests().windows if release.covers(variant, build)), None)
