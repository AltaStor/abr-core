# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What the user chooses for a restore to another platform, and the server's defaults for what was not chosen."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Mapping

from python.srv.core.server_defaults import shipped_default
from python.srv.services.api_errors import ApiError, api_error

LOGGER = logging.getLogger(__name__)

# The guest is changed to boot and work on the target platform, or its disks are written as they are.
ADAPT, DISK_ONLY = "adapt", "disk_only"
# Static addresses are set again on the new adapters, or the guest asks a DHCP server.
KEEP, DHCP = "keep", "dhcp"
MODES, NETWORKS = (ADAPT, DISK_ONLY), (KEEP, DHCP)
NETWORK_SETTING = "ALTASTOR_CROSS_RESTORE_NETWORK"
MAC_SETTING = "ALTASTOR_CROSS_RESTORE_MAC_ADDRESSES"
GUEST_CHOICES = ("network", "remove_tools", "install_tools", "wait_for_first_boot")


@dataclass(frozen=True)
class Choices:
    """network is None in disk-only mode, which leaves the guest alone. A model of None is the target's default. vlans
    holds the chosen VLANs by the position of the adapter, None for no VLAN; the others stay as recorded."""

    mode: str
    network: str | None
    keep_mac: bool
    remove_tools: bool
    install_tools: bool
    wait_for_first_boot: bool
    disk_controller: str | None = None
    adapter_model: str | None = None
    cluster_role: bool | None = None
    vlans: Mapping[int, int | None] = field(default_factory=dict)

    @property
    def adapts(self) -> bool:
        return self.mode == ADAPT


def invalid(message: str, **details: Any) -> ApiError:
    return api_error(422, "invalid_conversion", message, **details)


def _setting(name: str, allowed: tuple[str, ...]) -> str:
    value = os.environ.get(name, "").strip().lower()
    if value in allowed:
        return value
    fallback = shipped_default(name) or allowed[0]
    if value:
        LOGGER.warning("Invalid %s=%r, it must be %s; using %s", name, value, " or ".join(allowed), fallback)
    return fallback


def default_network() -> str:
    return _setting(NETWORK_SETTING, NETWORKS)


def keeps_mac_by_default() -> bool:
    return _setting(MAC_SETTING, ("new", KEEP)) == KEEP


def _one_of(block: Mapping[str, Any], name: str, allowed: tuple[str, ...], default: str) -> str:
    value = str(block.get(name) or "").strip().lower().replace("-", "_") or default
    if value not in allowed:
        raise invalid(f"conversion.{name} must be one of: {', '.join(allowed)}", value=block.get(name))
    return value


def parse(
    block: Any,
    *,
    keep_mac: bool | None,
    mac_available: bool,
    power_on: bool,
    cluster_role: bool | None,
    vlans: Mapping[int, int | None] | None = None,
) -> Choices:
    """The choices of a request. A MAC address default of the server that the restore point cannot follow falls back
    to new addresses; the same choice made by the user stays, for the report to refuse."""
    if not isinstance(block, Mapping):
        raise invalid("conversion must be an object with the choices for a restore to another platform")
    mode = _one_of(block, "mode", MODES, ADAPT)
    if mode == DISK_ONLY:
        asked = [name for name in GUEST_CHOICES if block.get(name) not in (None, False, "")]
        if asked:
            raise invalid(f"A disk-only restore changes nothing in the guest, so it takes no {', '.join(asked)}")
    adapts = mode == ADAPT
    wait = bool(block.get("wait_for_first_boot"))
    if wait and not power_on:
        raise invalid("wait_for_first_boot needs the VM powered on after the restore: set power_on_after_restore too")
    return Choices(
        mode=mode,
        network=_one_of(block, "network", NETWORKS, default_network()) if adapts else None,
        keep_mac=keeps_mac_by_default() and mac_available if keep_mac is None else keep_mac,
        remove_tools=adapts and block.get("remove_tools") is not False,
        install_tools=adapts and block.get("install_tools") is not False,
        wait_for_first_boot=wait,
        disk_controller=str(block.get("disk_controller") or "").strip().lower() or None,
        adapter_model=str(block.get("adapter_model") or "").strip().lower() or None,
        cluster_role=cluster_role,
        vlans=vlans or {},
    )


def is_conversion(task: Mapping[str, Any]) -> bool:
    parameters = task.get("parameters")
    return isinstance(parameters, Mapping) and isinstance(parameters.get("conversion"), Mapping)
