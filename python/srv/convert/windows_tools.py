# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The guest tools of the source platform in a Windows guest.

Their services are turned off before Windows starts, so that none of them fails or slows the start on other hardware.
Their uninstallers need a running Windows, so the first boot runs them. What it has to remove is found here.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from python.srv.convert import appliance, registry, windows_files
from python.srv.convert.context import Context
from python.srv.convert.registry import DWORD, MULTI_SZ

DISABLED = 4
# Services that Windows starts by itself. One that starts on demand stays: it can belong to a device that is there.
STARTED = frozenset({0, 1, 2})
FILTERS = ("UpperFilters", "LowerFilters")
UNINSTALL = tuple(f"{view}Microsoft\\Windows\\CurrentVersion\\Uninstall" for view in ("", "WOW6432Node\\"))
PRODUCT_CODE = re.compile(r"\{[0-9A-Fa-f-]{36}\}")
NO_RESTART = "/norestart"


def _is_of_windows(context: Context, hive: registry.Hive, key: str, name: str) -> bool:
    """Whether a driver of the list is one of Windows with the same name. Old tools can also have left a driver
    without its file."""
    path = windows_files.program_path(hive.get(key, "ImagePath") or "", name, str(context.system["drive"]))
    found = windows_files.guest_path(context.g, path) if path else ""
    return context.g.is_file(found) and windows_files.company(context.g, found).startswith("Microsoft")


def _old_services(context: Context, hive: registry.Hive) -> list[str]:
    """The services and drivers of the tools that Windows has. Only names of drivers can be those of Windows too."""
    leftovers = context.source.leftovers
    found = []
    for name in (*leftovers.services, *leftovers.drivers):
        key = f"{hive.control_set()}\\Services\\{name}"
        if hive.get(key, "Start") is None:
            continue
        if name in leftovers.services or not _is_of_windows(context, hive, key, name):
            found.append(name)
    return found


def _turn_off(context: Context, hive: registry.Hive, names: list[str]) -> None:
    off = []
    for control_set in hive.control_sets():
        for name in names:
            key = f"{control_set}\\Services\\{name}"
            if hive.get(key, "Start") in STARTED:
                hive.set(key, Start=(DWORD, DISABLED))
                off.append(name)
    if off:
        context.changed(f"turned off {', '.join(dict.fromkeys(off))}")


def _remove_filters(context: Context, hive: registry.Hive) -> None:
    """A filter that cannot load keeps every device of its class from working, such as the mouse."""
    drivers = {name.lower() for name in context.source.leftovers.drivers}
    for control_set in hive.control_sets():
        classes = f"{control_set}\\Control\\Class"
        for device_class in hive.keys(classes):
            key = f"{classes}\\{device_class}"
            for which in FILTERS:
                names = hive.get(key, which)
                if not isinstance(names, list):
                    continue
                kept = [name for name in names if name.lower() not in drivers]
                if kept != names:
                    hive.set(key, **{which: (MULTI_SZ, kept)})
                    gone = ", ".join(name for name in names if name not in kept)
                    context.changed(f"took {gone} out of {which} of the class {hive.get(key, 'Class') or device_class}")


def _old_devices(context: Context, hive: registry.Hive) -> list[str]:
    """The devices of the source platform, by the names that Windows keeps them under."""
    wanted = tuple(name.lower() for name in context.source.leftovers.devices)
    found = []
    devices = f"{hive.control_set()}\\Enum"
    for bus in {name.partition("\\")[0] for name in context.source.leftovers.devices}:
        for device in hive.keys(f"{devices}\\{bus}"):
            if f"{bus}\\{device}\\".lower().startswith(wanted):
                found += [f"{bus}\\{device}\\{instance}" for instance in hive.keys(f"{devices}\\{bus}\\{device}")]
    return sorted(found)


def _command(product: Mapping[str, Any]) -> str | None:
    """The command that removes a product without questions. The first boot restarts Windows itself, once, so a setup
    that is a bundle of several products is told to leave that."""
    command = product.get("QuietUninstallString")
    if command and "BundleProviderKey" in product and NO_RESTART not in str(command).lower():
        return f"{command} {NO_RESTART}"
    return str(command) if command else None


def _products(context: Context) -> list[dict[str, Any]]:
    """The installed tools. The setup that installed several products comes first, since it removes them all."""
    wanted = tuple(name.lower() for name in context.source.leftovers.products)
    found = []
    with registry.opened(context.g, "SOFTWARE") as hive:
        for key in UNINSTALL:
            for name in hive.keys(key):
                product = hive.values(f"{key}\\{name}")
                title = str(product.get("DisplayName") or "")
                if not title.lower().startswith(wanted):
                    continue
                installer = product.get("WindowsInstaller") == 1 and PRODUCT_CODE.fullmatch(name)
                found.append(
                    {
                        "name": title,
                        "version": str(product.get("DisplayVersion") or ""),
                        "product_code": name if installer else None,
                        "command": None if installer else _command(product),
                    }
                )
    return sorted(found, key=lambda product: (product["command"] is None, product["name"]))


def retire(context: Context) -> None:
    if context.source is None:
        return
    leftovers = context.source.leftovers
    removes = bool(context.options.get("remove_tools", True))
    with registry.opened(context.g, "SYSTEM", write=removes) as hive:
        context.first_boot["remove_devices"] = {"instance_ids": _old_devices(context, hive)}
        services = _old_services(context, hive) if removes else []
        if removes:
            _turn_off(context, hive, services)
            _remove_filters(context, hive)
    if not removes or not leftovers.products:
        return
    try:
        products = _products(context)
    except RuntimeError as exc:
        products = []
        text = "The list of installed programs cannot be read, so the first start does not run the uninstallers of"
        context.warn("products_unknown", f"{text} {context.source.name}: {appliance.reason(exc)}")
    if not products and not services:
        return
    context.first_boot["remove_tools"] = {
        "products": products,
        # What an uninstaller leaves, and what to remove one by one when it refuses to run on another platform
        "services": services,
        "folders": [
            folder
            for folder in leftovers.folders
            if context.g.is_dir(windows_files.guest_path(context.g, folder.replace("\\", "/")))
        ],
        "registry_keys": list(leftovers.registry_keys),
        "driver_vendors": list(leftovers.vendors),
    }
    names = ", ".join(f"{product['name']} {product['version']}".strip() for product in products)
    if names:
        context.changed(f"left the removal of {names} to the first start")
