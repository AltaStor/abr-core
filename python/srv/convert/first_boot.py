# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What a changed Windows guest does at its first start: a service with its files, and the steps it goes through.

steps.json is the order for abr-firstboot.exe. format is its version: the agent refuses one that it does not know.
The agent runs the steps in their order, tries each up to the given number of times, restarts Windows once when one of
them asks for it, and removes itself. It leaves firstboot.log and report.json, and takes steps.json, the drivers and
the installers away once it is done. Its sources are in abr-disk-tools, folder guest-agent, with the fields of both
files.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from python.srv.convert import payloads, profiles, registry, windows_files
from python.srv.convert.context import Context
from python.srv.convert.registry import DWORD, EXPAND_SZ, SZ
from python.srv.flr.worker import WorkerError

FORMAT = 1
PRODUCT_FOLDER = "/ProgramData/AltaStor"
FOLDER = f"{PRODUCT_FOLDER}/FirstBoot"
STEPS_FILE = "steps.json"
SERVICE = "AltaStorFirstBoot"
IMAGE = f"%SystemDrive%\\ProgramData\\AltaStor\\FirstBoot\\{payloads.AGENT}"
TRIES = 3
DEVICE_SECONDS = 180
OWN_PROCESS, AUTOMATIC, IGNORE_ERRORS = 0x10, 2, 0


def _drivers(context: Context) -> dict[str, str]:
    """The files of the driver packages by their names in the folder of the first boot."""
    found = {}
    root = os.path.join(context.folder, "payload", "drivers")
    for name in context.target.windows.packages:
        for file in sorted(os.listdir(os.path.join(root, name))):
            found[f"drivers/{name}/{file}"] = os.path.join(root, name, file)
    return found


def _installer(context: Context) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """The step that installs the tools of the target, and its files."""
    wanted, given = context.target.windows, context.options["payloads"]
    if not context.options.get("install_tools", True) or not wanted.tools:
        return None, {}
    sources: list[dict[str, str]] = [{"cd": wanted.cd_installer}] if wanted.cd_installer else []
    files = {}
    if wanted.installer:
        files[f"tools/{wanted.installer}"] = os.path.join(context.folder, "payload", wanted.installer)
    elif given.get("installer"):
        files[f"tools/{os.path.basename(given['installer'])}"] = given["installer"]
    sources += [{"file": name} for name in files]
    step = {"name": "install_tools", "sources": sources, "arguments": wanted.installer_arguments}
    if wanted.installed_as:
        # A host takes its CD out again once the tools are there, and the agent can be started once more after that
        step["product"] = wanted.installed_as
    return step, files


def _has_network_driver(context: Context, files: dict[str, str]) -> bool:
    """Whether the new adapters work before the tools of the target are there."""
    known = {name.lower() for name in context.system["driver_packages"]}
    known |= {os.path.basename(name).lower() for name in files}
    return not context.network.windows_inf or bool(known.intersection(context.network.windows_inf))


def _steps(context: Context, drivers: dict[str, str], install: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Old devices go first, since a static address and the name of a connection stay with the adapter that had them.
    The tools come after the network, unless they bring the driver of the adapters."""
    left = context.first_boot
    packages = [name for name in drivers if name.endswith(".inf")]
    network = {"name": "set_network", **left["set_network"]} if "set_network" in left else None
    early = _has_network_driver(context, drivers)
    removal = {"name": "remove_tools", **left["remove_tools"]} if "remove_tools" in left else None
    devices = left.get("remove_devices", {"instance_ids": []})
    policy = {"name": "set_san_policy", **left["set_san_policy"]} if "set_san_policy" in left else None
    ordered = [
        {"name": "add_drivers", "packages": packages} if packages else None,
        {"name": "remove_devices", **devices} if devices["instance_ids"] else None,
        network if early else None,
        removal,
        install,
        None if early else network,
        policy,
    ]
    return [step for step in ordered if step]


def _earlier(context: Context) -> dict[str, Any]:
    """The steps of an earlier change whose first start never came."""
    path = windows_files.guest_path(context.g, f"{FOLDER}/{STEPS_FILE}")
    if not context.g.is_file(path):
        return {}
    try:
        return {step["name"]: step for step in json.loads(context.g.read_file(path))["steps"]}
    except (ValueError, TypeError, KeyError):
        return {}


def _register(context: Context) -> None:
    with registry.opened(context.g, "SYSTEM", write=True) as hive:
        for control_set in hive.control_sets():
            key = f"{control_set}\\Services\\{SERVICE}"
            hive.remove(key)
            hive.set(
                key,
                Type=(DWORD, OWN_PROCESS),
                Start=(DWORD, AUTOMATIC),
                ErrorControl=(DWORD, IGNORE_ERRORS),
                ObjectName=(SZ, "LocalSystem"),
                DisplayName=(SZ, "AltaStor first boot"),
                Description=(SZ, "Finishes the restore of this computer to another platform and removes itself"),
                ImagePath=(EXPAND_SZ, IMAGE),
            )


def stage(context: Context) -> None:
    given = context.options["payloads"]
    if not given.get("agent"):
        raise WorkerError("agent_missing", f"This server has no {payloads.AGENT}")
    g = context.g
    earlier = _earlier(context)
    if "set_san_policy" in earlier and "set_san_policy" not in context.first_boot:
        context.first_boot["set_san_policy"] = {"value": earlier["set_san_policy"].get("value")}
    product, folder = (windows_files.guest_path(g, path) for path in (PRODUCT_FOLDER, FOLDER))
    windows_files.make_private_folder(g, product)
    g.rm_rf(folder)
    windows_files.make_private_folder(g, folder)
    drivers = _drivers(context)
    install, installers = _installer(context)
    order = {
        "format": FORMAT,
        "session": context.options.get("session"),
        "written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source_platform": context.options.get("source_platform"),
        "target_platform": context.target.platform,
        "status": context.target.status,
        "tries": TRIES,
        "device_seconds": DEVICE_SECONDS,
        "steps": _steps(context, drivers, install),
    }
    content = (json.dumps(order, indent=2) + "\n").encode()
    files = {payloads.AGENT: given["agent"], **drivers, **installers, STEPS_FILE: content}
    windows_files.put_private(g, folder, files)
    _register(context)
    names = ", ".join(step["name"] for step in order["steps"]) or "none"
    context.changed(f"set up the first boot with the steps {names}")


def unpack(g: Any, target: profiles.PlatformProfile, virtio_win: str, folder: str) -> None:
    """Copies what Windows gets from the ISO to a local folder. virtio_win is the folder of its release there."""
    wanted = target.windows
    g.mount_ro(payloads.ISO_DEVICE, "/")
    try:
        for name, package in wanted.packages.items():
            local = os.path.join(folder, "payload", "drivers", name)
            os.makedirs(local, exist_ok=True)
            source = f"/{package.folder}/{virtio_win}/amd64"
            for file in g.ls(source):
                # Symbols for a debugger are most of it, and no installation needs them.
                if not file.lower().endswith((".pdb", ".md")):
                    g.download(f"{source}/{file}", os.path.join(local, file))
        if wanted.installer:
            g.download(f"/{wanted.installer}", os.path.join(folder, "payload", wanted.installer))
    except RuntimeError as exc:
        raise WorkerError("drivers_missing", f"The drivers on the ISO cannot be read: {exc}") from None
    finally:
        g.umount_all()
