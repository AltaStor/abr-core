# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What a Windows guest gets from the backup server: the first-boot agent, drivers, and installers of guest tools.

The agent comes with abr-core. The rest are files of the vendors in a folder of the server. The profile of each
platform names them.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from python.srv.convert import profiles
from python.srv.convert.support import Problem

AGENT = "abr-firstboot.exe"
# The ISO is a drive of the appliance with this name, apart from the disks of the guest.
ISO_LABEL = "payload"
ISO_DEVICE = f"/dev/disk/guestfs/{ISO_LABEL}"


@dataclass(frozen=True)
class Store:
    """Where the server has them. agent is None when this server has none."""

    folder: Path
    agent: Path | None


@dataclass(frozen=True)
class Chosen:
    """What one platform gets. installer is a file of its own, not one on the ISO."""

    agent: str | None = None
    iso: str | None = None
    iso_version: str | None = None
    installer: str | None = None

    def fields(self) -> dict[str, Any]:
        """The form the worker takes it in."""
        return {"agent": self.agent, "iso": self.iso, "iso_version": self.iso_version, "installer": self.installer}


def _version(name: str) -> tuple[int, ...]:
    return tuple(int(number) for number in re.findall(r"\d+", name))


def _newest(folder: Path, pattern: str) -> Path | None:
    if not pattern or not folder.is_dir():
        return None
    found = [
        item for item in folder.iterdir() if fnmatch.fnmatch(item.name.lower(), pattern.lower()) and item.is_file()
    ]
    return max(found, key=lambda item: _version(item.name), default=None)


def choose(store: Store, target: profiles.PlatformProfile) -> Chosen:
    """The tested version of the ISO when the folder has it, otherwise the newest one."""
    wanted = target.windows
    iso = _newest(store.folder, wanted.iso.replace("*", wanted.iso_version)) or _newest(store.folder, wanted.iso)
    version = re.search(r"\d+(\.\d+)+", iso.name) if iso else None
    installer = _newest(store.folder, wanted.installer_file)
    return Chosen(
        agent=str(store.agent) if store.agent else None,
        iso=str(iso) if iso else None,
        iso_version=version.group() if version else None,
        installer=str(installer) if installer else None,
    )


def problems(store: Store, target: profiles.PlatformProfile) -> tuple[list[Problem], list[Problem]]:
    """Refusals and warnings about what this server lacks for a Windows guest on the target."""
    chosen, wanted = choose(store, target), target.windows
    refused, warned = [], []
    if chosen.agent is None:
        text = f"This server has no {AGENT}, which finishes the change of a Windows guest at its first start"
        refused.append(Problem("agent_missing", text))
    if wanted.iso and chosen.iso is None:
        text = f"Windows needs drivers for {target.name}, and {store.folder} has no {wanted.iso}"
        refused.append(Problem("drivers_missing", f"{text}. Put {wanted.iso.replace('*', wanted.iso_version)} there"))
    elif wanted.iso and chosen.iso_version != wanted.iso_version:
        name = Path(chosen.iso or "").name
        text = f"The drivers come from {name}, and ABR was tested with {wanted.iso.replace('*', wanted.iso_version)}"
        warned.append(Problem("drivers_untested", text))
    return refused, warned
