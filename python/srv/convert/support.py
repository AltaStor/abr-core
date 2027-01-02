# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What rules out a change of an inspected guest, and what to know before it.

The server asks it for the report before the restore, and the worker again before it changes anything.
It works on what an inspection found, in the form of its JSON.
"""

from __future__ import annotations

from typing import Any, Mapping, NamedTuple

from python.srv.convert import profiles

ENCRYPTED = {"crypto_luks": "LUKS", "bitlocker": "BitLocker"}


class Problem(NamedTuple):
    """code is stable, text is for the user."""

    code: str
    text: str


def system_name(system: Mapping[str, Any]) -> str:
    return str(system.get("name") or system.get("distribution") or "the guest")


def _encrypted_text(volumes: list[Mapping[str, Any]]) -> str:
    return ", ".join(f"{volume['device']} ({ENCRYPTED.get(str(volume['type']), volume['type'])})" for volume in volumes)


def _release_problem(system: Mapping[str, Any]) -> Problem | None:
    guests = profiles.guests()
    if system["family"] == profiles.WINDOWS:
        if any(release.covers(str(system["variant"]), int(system["build"])) for release in guests.windows):
            return None
        known = ", ".join(release.name for release in guests.windows)
        name = f"{system_name(system)}, build {system['build']}"
    elif system["family"] == profiles.LINUX:
        distribution, version = str(system["distribution"]), str(system["version"])
        if any(release.covers(distribution, version) for release in guests.linux):
            return None
        known = "; ".join(f"{release.name} {', '.join(release.versions)}" for release in guests.linux)
        name = system_name(system)
    else:
        known, name = "Windows and Linux", system_name(system)
    return Problem("guest_version", f"The guest is {name}, which ABR does not change. It changes {known}")


def _hibernated_text(system: Mapping[str, Any]) -> str:
    if system["family"] == profiles.WINDOWS:
        return (
            "Windows was hibernated or shut down with Fast Startup, so its disks belong to an open session. Shut it "
            "down with shutdown /s /f /t 0 and restore a backup taken after that"
        )
    return (
        "The guest was hibernated, so its disks belong to an open session. Start it, shut it down and restore a backup "
        "taken after that"
    )


def refusals(found: Mapping[str, Any]) -> list[Problem]:
    """What rules out a change of the guest on any platform. found is the answer of an inspection."""
    systems, encrypted = found["systems"], found["encrypted"]
    if not systems:
        if encrypted:
            text = f"No operating system can be read, and these volumes are encrypted: {_encrypted_text(encrypted)}"
            return [Problem("guest_encrypted", f"{text}. The guest can be changed once it is decrypted")]
        if found["damaged"]:
            volumes = ", ".join(found["damaged"])
            text = f"No operating system can be read, and the NTFS of these volumes is damaged: {volumes}"
            return [Problem("volume_damaged", f"{text}. Run chkdsk /f in the source VM and back it up again")]
        return [
            Problem("guest_not_found", "No Windows or Linux was found on the disks, so there is no guest to change")
        ]
    if len(systems) > 1:
        names = ", ".join(f"{system_name(system)} on {system['root']}" for system in systems)
        return [
            Problem("several_guests", f"The disks hold {len(systems)} operating systems, and ABR changes one: {names}")
        ]
    system = systems[0]
    problems = []
    if system["architecture"] not in profiles.guests().architectures:
        known = ", ".join(profiles.guests().architectures)
        text = (
            f"The guest is built for {system['architecture'] or 'an unknown processor'}, and ABR changes {known} only"
        )
        problems.append(Problem("guest_architecture", text))
    release = _release_problem(system)
    if release is not None:
        problems.append(release)
    if system["hibernated"]:
        problems.append(Problem("guest_hibernated", _hibernated_text(system)))
    return problems


def _without(system: Mapping[str, Any], needed: tuple[str, ...]) -> dict[str, list[str]]:
    """The kernels of a Linux guest that lack one of the modules, each with what it lacks."""
    lacking = {}
    for kernel in system["kernels"]:
        missing = [module for module in needed if module not in kernel["modules"]]
        if missing:
            lacking[kernel["version"]] = missing
    return lacking


def _lacking_text(lacking: Mapping[str, list[str]]) -> str:
    return ", ".join(f"{version} ({', '.join(modules)})" for version, modules in lacking.items())


def _windows_problems(
    system: Mapping[str, Any],
    boot: profiles.Hardware,
    network: profiles.Hardware,
    target: profiles.PlatformProfile,
    installs_tools: bool,
) -> tuple[list[Problem], list[Problem]]:
    """The drivers of the target's payload count as there. Its tools bring the driver of an adapter too."""
    packages = target.windows.packages
    missing = [name for name in boot.windows_drivers if name not in system["drivers"] and name not in packages]
    refused, warned = [], []
    if missing:
        text = f"{system_name(system)} has no driver for its disks on {target.name}: {', '.join(missing)}"
        refused.append(Problem("driver_missing", f"{text}. Choose another disk controller"))
    known = {*system["driver_packages"], *(f"{name}.inf" for name in packages)}
    if network.windows_inf and not known.intersection(network.windows_inf):
        text = f"{system_name(system)} has no driver for its network adapters on {target.name}"
        if not target.windows.tools:
            warned.append(Problem("network_driver_missing", f"{text}. Choose another adapter model"))
        elif not installs_tools:
            text = f"{text}, and {target.windows.tools} would bring it. Install them, or choose another adapter model"
            warned.append(Problem("network_driver_missing", text))
    return refused, warned


def hardware_problems(
    found: Mapping[str, Any],
    boot: profiles.Hardware,
    network: profiles.Hardware,
    target: profiles.PlatformProfile,
    *,
    installs_tools: bool = True,
) -> tuple[list[Problem], list[Problem]]:
    """Refusals and warnings about the drivers that the guest needs on the target."""
    system, platform = found["systems"][0], target.name
    if system["family"] == profiles.WINDOWS:
        return _windows_problems(system, boot, network, target, installs_tools)
    if system["family"] != profiles.LINUX:
        return [], []
    if not system["kernels"]:
        text = "No kernel was found in the guest, so ABR cannot make it start on other hardware"
        return [Problem("kernel_not_found", text)], []
    refused, warned = [], []
    lacking = _without(system, boot.linux_modules)
    if len(lacking) == len(system["kernels"]):
        text = f"No kernel of the guest has the drivers for its disks on {platform}: {_lacking_text(lacking)}"
        refused.append(Problem("kernel_driver_missing", text))
    elif lacking:
        text = (
            f"These kernels of the guest cannot start on {platform}, since they lack drivers: {_lacking_text(lacking)}"
        )
        warned.append(Problem("kernel_cannot_start", text))
    lacking = _without(system, network.linux_modules)
    if lacking:
        text = (
            f"These kernels of the guest have no network on {platform}, drivers are missing: {_lacking_text(lacking)}"
        )
        warned.append(Problem("kernel_without_network", text))
    return refused, warned


def warnings(found: Mapping[str, Any]) -> list[Problem]:
    """What to know before a change of the guest on any platform, when nothing rules it out."""
    if not found["encrypted"]:
        return []
    text = f"These volumes are encrypted and stay as they are: {_encrypted_text(found['encrypted'])}"
    return [Problem("volume_encrypted", f"{text}. The guest may ask for their keys on the new hardware")]
